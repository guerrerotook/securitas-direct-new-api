import { afterEach, describe, expect, it, vi } from "vitest";
import { makeHass } from "../fixtures/hass.js";
import {
  autoForceCalls,
  autoForceCheckbox as checkbox,
  autoForceToggle as toggle,
} from "../fixtures/ha-alarm-dom.js";
import { importMoreInfo } from "../fixtures/more-info.js";

const ENTITY = "alarm_control_panel.test";

await importMoreInfo();

function makeState({
  state = "disarmed",
  armExceptionActive = false,
  forceArmAvailable = false,
  armExceptions = [],
  autoForceArmEnabled = true,
  autoForceArmActive = false,
  entityId = ENTITY,
} = {}) {
  return {
    entity_id: entityId,
    state,
    attributes: {
      arm_exception_active: armExceptionActive,
      force_arm_available: forceArmAvailable,
      arm_exceptions: armExceptions,
      auto_force_arm_enabled: autoForceArmEnabled,
      auto_force_arm_active: autoForceArmActive,
    },
  };
}

function push(element, stateOverrides, { callService } = {}) {
  const stateObj = makeState(stateOverrides);
  const hass = makeHass({
    ...(callService ? { callService } : {}),
    states: { [stateObj.entity_id]: stateObj },
  });
  element.hass = hass;
  element.stateObj = stateObj;
  return hass;
}

function mountMoreInfo(stateOverrides = {}, { callService } = {}) {
  const element = document.createElement("more-info-verisure-owa-alarm");
  const callServiceFn = callService || vi.fn(async () => {});
  push(element, stateOverrides, { callService: callServiceFn });
  document.body.appendChild(element);
  return { element, callService: callServiceFn };
}

afterEach(() => {
  document.body.innerHTML = "";
  vi.clearAllMocks();
});

describe("More Info auto-force tick box visibility (capability gate)", () => {
  it("shows the tick box when auto_force_arm_enabled is true and disarmed", () => {
    const { element } = mountMoreInfo();
    expect(toggle(element)).not.toBeNull();
    expect(checkbox(element)).not.toBeNull();
  });

  it("hides the tick box when auto_force_arm_enabled is false", () => {
    const { element } = mountMoreInfo({ autoForceArmEnabled: false });
    expect(toggle(element)).toBeNull();
  });

  it("hides the tick box when the alarm is already armed", () => {
    const { element } = mountMoreInfo({ state: "armed_away" });
    expect(toggle(element)).toBeNull();
  });

  it("re-renders to show the tick box when the capability gate turns on", () => {
    const { element } = mountMoreInfo({ autoForceArmEnabled: false });
    expect(toggle(element)).toBeNull();

    push(element, { autoForceArmEnabled: true });
    expect(toggle(element)).not.toBeNull();
  });
});

describe("More Info server-side auto-force toggle", () => {
  it("reflects auto_force_arm_active from entity state updates", () => {
    const { element } = mountMoreInfo({ autoForceArmActive: false });
    expect(checkbox(element).checked).toBe(false);

    push(element, { autoForceArmActive: true });
    expect(checkbox(element).checked).toBe(true);
  });

  it("checking the box calls verisure_owa.set_auto_force_arm", () => {
    const { element, callService } = mountMoreInfo({ autoForceArmActive: false });
    const cb = checkbox(element);
    cb.checked = true;
    cb.dispatchEvent(new Event("change", { bubbles: true, composed: true }));

    expect(callService).toHaveBeenCalledWith("verisure_owa", "set_auto_force_arm", {
      entity_id: ENTITY,
      enabled: true,
    });
  });

  it("clicking the label calls verisure_owa.set_auto_force_arm", () => {
    const { element, callService } = mountMoreInfo({ autoForceArmActive: false });
    toggle(element).querySelector("span").click();

    expect(callService).toHaveBeenCalledWith("verisure_owa", "set_auto_force_arm", {
      entity_id: ENTITY,
      enabled: true,
    });
  });

  it("reverts checkbox and notifies when set_auto_force_arm rejects", async () => {
    const callService = vi.fn().mockRejectedValue(new Error("forbidden"));
    const { element } = mountMoreInfo({ autoForceArmActive: false }, { callService });
    const notified = vi.fn();
    element.shadowRoot.addEventListener("hass-notification", notified);

    const cb = checkbox(element);
    cb.checked = true;
    cb.dispatchEvent(new Event("change"));
    await Promise.resolve();
    await Promise.resolve();

    expect(cb.checked).toBe(false);
    expect(cb.disabled).toBe(false);
    expect(notified).toHaveBeenCalledOnce();
  });

  it("does not trigger browser-side force_arm when an exception arrives", () => {
    const { element, callService } = mountMoreInfo({ autoForceArmActive: true });
    push(element, { state: "arming", autoForceArmActive: true }, { callService });
    push(
      element,
      {
        state: "disarmed",
        autoForceArmActive: true,
        forceArmAvailable: true,
        armExceptions: ["Door"],
      },
      { callService },
    );

    expect(autoForceCalls(callService)).toEqual([]);
  });

  it("acts on the currently displayed alarm when switched in place or re-added", async () => {
    const other = "alarm_control_panel.other";
    const callService = vi.fn(async () => {});
    const { element } = mountMoreInfo(
      { entityId: ENTITY, autoForceArmActive: false },
      { callService },
    );

    const stateA = makeState({ entityId: ENTITY, autoForceArmActive: false });
    const stateB = makeState({ entityId: other, autoForceArmActive: false });
    const bothHass = makeHass({ callService, states: { [ENTITY]: stateA, [other]: stateB } });

    // Switch in place from A to B.
    element.hass = bothHass;
    element.stateObj = stateB;
    toggle(element).querySelector("span").click();
    await Promise.resolve();
    await Promise.resolve();

    expect(callService).toHaveBeenCalledWith("verisure_owa", "set_auto_force_arm", {
      entity_id: other,
      enabled: true,
    });

    // Remove and re-add pointing back to A, then click label.
    callService.mockClear();
    element.remove();
    element.hass = bothHass;
    element.stateObj = stateA;
    document.body.appendChild(element);
    toggle(element).querySelector("span").click();
    await Promise.resolve();
    await Promise.resolve();

    expect(callService).toHaveBeenCalledWith("verisure_owa", "set_auto_force_arm", {
      entity_id: ENTITY,
      enabled: true,
    });
  });
});
