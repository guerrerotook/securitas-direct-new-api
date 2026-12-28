import { describe, it, expect, vi, afterEach } from "vitest";
import "../../custom_components/securitas/www/verisure-owa-alarm-card.js";
import { makeHass } from "../fixtures/hass.js";
import { makeAlarmEntity } from "../fixtures/entities.js";

const ENTITY = "alarm_control_panel.test";

function mountAlarmCard({ config = {}, hass = makeHass() } = {}) {
  const el = document.createElement("verisure-owa-alarm-card");
  el.setConfig({ type: "custom:verisure-owa-alarm-card", entity: ENTITY, ...config });
  el.hass = hass;
  document.body.appendChild(el);
  return el;
}

function disarmed(overrides = {}) {
  return makeAlarmEntity({ state: "disarmed", autoForceArmEnabled: true, ...overrides });
}

afterEach(() => {
  document.body.innerHTML = "";
  vi.clearAllMocks();
});

describe("auto-force tick box visibility (capability gate)", () => {
  it("shows the tick box when auto_force_arm_enabled is true and disarmed", () => {
    const card = mountAlarmCard({
      hass: makeHass({ states: { [ENTITY]: disarmed() } }),
    });
    expect(card.shadowRoot.querySelector(".auto-force-toggle")).not.toBeNull();
    expect(card.shadowRoot.querySelector(".auto-force-checkbox")).not.toBeNull();
  });

  it("hides the tick box when auto_force_arm_enabled is false", () => {
    const card = mountAlarmCard({
      hass: makeHass({
        states: { [ENTITY]: makeAlarmEntity({ state: "disarmed", autoForceArmEnabled: false }) },
      }),
    });
    expect(card.shadowRoot.querySelector(".auto-force-toggle")).toBeNull();
  });

  it("re-renders to show the tick box when the capability gate turns on", () => {
    const card = mountAlarmCard({
      hass: makeHass({
        states: { [ENTITY]: makeAlarmEntity({ state: "disarmed", autoForceArmEnabled: false }) },
      }),
    });
    expect(card.shadowRoot.querySelector(".auto-force-toggle")).toBeNull();

    card.hass = makeHass({
      states: { [ENTITY]: makeAlarmEntity({ state: "disarmed", autoForceArmEnabled: true }) },
    });
    expect(card.shadowRoot.querySelector(".auto-force-toggle")).not.toBeNull();
  });

  it("hides the tick box when the alarm is already armed", () => {
    const card = mountAlarmCard({
      hass: makeHass({
        states: { [ENTITY]: makeAlarmEntity({ state: "armed_away", autoForceArmEnabled: true }) },
      }),
    });
    expect(card.shadowRoot.querySelector(".auto-force-toggle")).toBeNull();
  });
});

describe("auto-force tick box server state", () => {
  it("reflects auto_force_arm_active from entity state and re-renders on updates", () => {
    const card = mountAlarmCard({
      hass: makeHass({ states: { [ENTITY]: disarmed({ autoForceArmActive: false }) } }),
    });
    expect(card.shadowRoot.querySelector(".auto-force-checkbox").checked).toBe(false);

    card.hass = makeHass({ states: { [ENTITY]: disarmed({ autoForceArmActive: true }) } });
    expect(card.shadowRoot.querySelector(".auto-force-checkbox").checked).toBe(true);
  });

  it("calls verisure_owa.set_auto_force_arm when toggled", () => {
    const callService = vi.fn(async () => {});
    const card = mountAlarmCard({
      hass: makeHass({
        callService,
        states: { [ENTITY]: disarmed({ autoForceArmActive: false }) },
      }),
    });
    const cb = card.shadowRoot.querySelector(".auto-force-checkbox");
    cb.checked = true;
    cb.dispatchEvent(new Event("change"));
    expect(callService).toHaveBeenCalledWith("verisure_owa", "set_auto_force_arm", {
      entity_id: ENTITY,
      enabled: true,
    });
  });

  it("reverts checkbox and notifies when set_auto_force_arm fails", async () => {
    const callService = vi.fn().mockRejectedValue(new Error("boom"));
    const card = mountAlarmCard({
      hass: makeHass({
        callService,
        states: { [ENTITY]: disarmed({ autoForceArmActive: false }) },
      }),
    });
    const notified = vi.fn();
    card.addEventListener("hass-notification", notified);

    const cb = card.shadowRoot.querySelector(".auto-force-checkbox");
    cb.checked = true;
    cb.dispatchEvent(new Event("change"));
    await Promise.resolve();
    await Promise.resolve();

    expect(cb.checked).toBe(false);
    expect(cb.disabled).toBe(false);
    expect(notified).toHaveBeenCalledOnce();
  });
});

describe("card arm dispatch delegates auto-force to the server", () => {
  it("dispatches alarm_arm_away without suppress_arm_exception_prompt or force_arm", () => {
    const callService = vi.fn(async () => {});
    const card = mountAlarmCard({
      hass: makeHass({ callService, states: { [ENTITY]: disarmed({ autoForceArmActive: true }) } }),
    });

    card.shadowRoot.querySelector('[data-action="arm_away"]').click();
    expect(callService).toHaveBeenCalledWith("alarm_control_panel", "alarm_arm_away", {
      entity_id: ENTITY,
    });

    card.hass = makeHass({
      callService,
      states: {
        [ENTITY]: disarmed({
          autoForceArmActive: true,
          forceArmAvailable: true,
          armExceptions: ["Kitchen Door"],
        }),
      },
    });

    expect(callService).toHaveBeenCalledTimes(1);
  });

  it("dispatches PIN arm without suppress_arm_exception_prompt", () => {
    const callService = vi.fn(async () => {});
    const card = mountAlarmCard({
      hass: makeHass({
        callService,
        states: {
          [ENTITY]: disarmed({
            autoForceArmActive: true,
            codeFormat: "number",
            codeArmRequired: true,
          }),
        },
      }),
    });

    card.shadowRoot.querySelector('[data-action="arm_away"]').click();
    const input = card.shadowRoot.getElementById("pin-keyboard-input");
    input.value = "1234";
    input.dispatchEvent(new Event("input"));
    card.shadowRoot.querySelector('[data-action="confirm-pin"]').click();

    expect(callService).toHaveBeenCalledTimes(1);
    expect(callService).toHaveBeenCalledWith("alarm_control_panel", "alarm_arm_away", {
      entity_id: ENTITY,
      code: "1234",
    });
  });

  it("swallows rejected arm service calls without a duplicate toast", async () => {
    const callService = vi.fn().mockRejectedValue({ code: "unknown_error", message: "arm failed" });
    const card = mountAlarmCard({
      hass: makeHass({ callService, states: { [ENTITY]: disarmed() } }),
    });
    const notified = vi.fn();
    card.addEventListener("hass-notification", notified);

    card.shadowRoot.querySelector('[data-action="arm_away"]').click();
    await Promise.resolve();
    await Promise.resolve();

    expect(callService).toHaveBeenCalledOnce();
    expect(notified).not.toHaveBeenCalled();
  });

  it("swallows rejected PIN submissions after keypad closes without a duplicate toast", async () => {
    const callService = vi.fn().mockRejectedValue({ code: "invalid_code", message: "invalid PIN" });
    const card = mountAlarmCard({
      hass: makeHass({
        callService,
        states: {
          [ENTITY]: disarmed({
            codeFormat: "number",
            codeArmRequired: true,
          }),
        },
      }),
    });
    const notified = vi.fn();
    card.addEventListener("hass-notification", notified);

    card.shadowRoot.querySelector('[data-action="arm_away"]').click();
    const input = card.shadowRoot.getElementById("pin-keyboard-input");
    input.value = "9999";
    input.dispatchEvent(new Event("input"));
    card.shadowRoot.querySelector('[data-action="confirm-pin"]').click();
    await Promise.resolve();
    await Promise.resolve();

    expect(callService).toHaveBeenCalledOnce();
    expect(notified).not.toHaveBeenCalled();
  });

  it("recovers checkbox state if callService throws synchronously", async () => {
    const callService = vi.fn(() => {
      throw new Error("boom");
    });
    const card = mountAlarmCard({
      hass: makeHass({
        callService,
        states: {
          [ENTITY]: disarmed({ autoForceArmActive: false }),
        },
      }),
    });
    const notified = vi.fn();
    card.addEventListener("hass-notification", notified);

    const checkbox = card.shadowRoot.querySelector(".auto-force-checkbox");
    checkbox.checked = true;
    checkbox.dispatchEvent(new Event("change"));
    await Promise.resolve();
    await Promise.resolve();

    expect(checkbox.disabled).toBe(false);
    expect(checkbox.checked).toBe(false);
    expect(notified).toHaveBeenCalledOnce();
  });
});
