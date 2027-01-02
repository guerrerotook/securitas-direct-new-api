import { afterEach, describe, expect, it, vi } from "vitest";
import {
  AutoForceTickBox,
  armExceptionDetails,
  armExceptionState,
  armExceptionTranslation,
  autoForceActive,
} from "../../custom_components/securitas/www/verisure-owa-arm-exception.js";
import { makeHass } from "../fixtures/hass.js";

const ENTITY = "alarm_control_panel.test";
const OTHER = "alarm_control_panel.other";

function stateOf({
  state = "disarmed",
  forceArmAvailable = false,
  autoForceArmEnabled = true,
  autoForceArmActive = false,
  entityId = ENTITY,
} = {}) {
  return {
    entity_id: entityId,
    state,
    attributes: {
      force_arm_available: forceArmAvailable,
      auto_force_arm_enabled: autoForceArmEnabled,
      auto_force_arm_active: autoForceArmActive,
    },
  };
}

afterEach(() => {
  document.body.innerHTML = "";
  vi.clearAllMocks();
});

describe("arming-exception shared helpers", () => {
  it("resolves regional, English and key fallbacks", () => {
    expect(armExceptionTranslation("es-MX", "cancel")).toBe("Cancelar");
    expect(armExceptionTranslation("unknown", "cancel")).toBe("Cancel");
    expect(armExceptionTranslation("unknown", "missing_key")).toBe("missing_key");
    expect(armExceptionTranslation(undefined, "action_failed_detail", { error: "$&" })).toBe(
      "The alarm action failed: $&",
    );
  });

  it("provides the auto-force label in every supported locale", () => {
    for (const lang of ["en", "es", "fr", "it", "pt", "pt-BR", "ca"]) {
      const value = armExceptionTranslation(lang, "auto_force_arm");
      expect(value).not.toBe("auto_force_arm");
      expect(value.length).toBeGreaterThan(0);
    }
  });

  it("speaks Catalan rather than falling back to English", () => {
    expect(armExceptionTranslation("ca", "force_arm")).toBe("Força l’armat");
    expect(armExceptionTranslation("ca", "cancel")).toBe("Cancel·la");
    expect(armExceptionTranslation("ca", "open_sensors")).toBe(
      "Sensor(s) obert(s) — armar igualment?",
    );
    expect(armExceptionTranslation("ca", "auto_force_arm")).toBe(
      "Força l’armat automàticament amb avisos de sensors",
    );
    expect(armExceptionTranslation("ca", "action_failed_detail", { error: "x" })).toBe(
      "L’acció de l’alarma ha fallat: x",
    );
  });

  it("normalizes missing, malformed and forceable entity state", () => {
    expect(armExceptionState()).toEqual({
      active: false,
      forceArmAvailable: false,
      sensors: [],
    });
    expect(
      armExceptionState({
        attributes: { force_arm_available: true, arm_exceptions: [1, "Window"] },
      }),
    ).toEqual({
      active: true,
      forceArmAvailable: true,
      sensors: ["1", "Window"],
    });
  });

  it("autoForceActive requires both gate and active attribute", () => {
    expect(autoForceActive(stateOf({ autoForceArmEnabled: false, autoForceArmActive: true }))).toBe(
      false,
    );
    expect(autoForceActive(stateOf({ autoForceArmEnabled: true, autoForceArmActive: false }))).toBe(
      false,
    );
    expect(autoForceActive(stateOf({ autoForceArmEnabled: true, autoForceArmActive: true }))).toBe(
      true,
    );
  });
});

describe("verisure-owa-arm-exception-alert public API", () => {
  it("updates all presentation state through one method", () => {
    const alert = document.createElement("verisure-owa-arm-exception-alert");
    const stateObj = {
      entity_id: "alarm_control_panel.test",
      attributes: { arm_exception_active: true, arm_exceptions: ["Patio"] },
    };
    const hass = makeHass({ language: undefined, locale: { language: "es" } });

    alert.update({
      hass,
      stateObj,
      entityId: "alarm_control_panel.test",
      presentation: "compact",
    });
    document.body.appendChild(alert);

    expect(alert.active).toBe(true);
    expect(alert.getAttribute("presentation")).toBe("compact");
    expect(alert.shadowRoot.textContent).toContain("Patio");

    alert.update({
      hass,
      stateObj,
      entityId: "alarm_control_panel.test",
      presentation: null,
    });
    expect(alert.getAttribute("presentation")).toBe("full");
    expect(alert.shadowRoot.querySelector("ha-button.cancel").textContent).toBe("Cancelar");
    expect(alert.shadowRoot.querySelector("style").textContent).toContain("grid-column: 2");
  });

  it("uses the generic notification for non-Error service rejections", async () => {
    const hass = makeHass();
    hass.callService = vi.fn().mockRejectedValue("offline");
    const alert = document.createElement("verisure-owa-arm-exception-alert");
    alert.update({
      hass,
      entityId: "alarm_control_panel.test",
      stateObj: {
        entity_id: "alarm_control_panel.test",
        attributes: { arm_exception_active: true, force_arm_available: true },
      },
    });
    const notification = vi.fn();
    alert.addEventListener("hass-notification", notification);
    document.body.appendChild(alert);

    alert.shadowRoot.querySelector("ha-button.force").click();
    await Promise.resolve();
    await Promise.resolve();

    expect(hass.callService).toHaveBeenCalledOnce();
    expect(notification.mock.calls[0][0].detail.message).toBe(
      "The alarm action failed. Please try again.",
    );
  });
});

describe("AutoForceTickBox (server-side toggle shared by More Info and the Tile)", () => {
  it("reflects server auto_force_arm_active and switches cleanly between entities", () => {
    const hass = makeHass();
    const box = new AutoForceTickBox();

    expect(
      box.update({ entityId: ENTITY, stateObj: stateOf({ autoForceArmActive: true }), hass }),
    ).toBe(true);
    expect(box.ticked).toBe(true);
    expect(box.checkbox.checked).toBe(true);

    expect(
      box.update({
        entityId: OTHER,
        stateObj: stateOf({ entityId: OTHER, autoForceArmActive: false }),
        hass,
      }),
    ).toBe(true);
    expect(box.entityId).toBe(OTHER);
    expect(box.ticked).toBe(false);
    expect(box.checkbox.checked).toBe(false);
  });

  it("calls verisure_owa.set_auto_force_arm on change and label click", async () => {
    const callService = vi.fn(async () => {});
    const hass = makeHass({ callService });
    const box = new AutoForceTickBox();
    box.update({ entityId: ENTITY, stateObj: stateOf({ autoForceArmActive: false }), hass });

    box.checkbox.checked = true;
    box.checkbox.dispatchEvent(new Event("change"));
    await Promise.resolve();
    await Promise.resolve();

    expect(callService).toHaveBeenCalledWith("verisure_owa", "set_auto_force_arm", {
      entity_id: ENTITY,
      enabled: true,
    });

    callService.mockClear();
    box.label.click();
    await Promise.resolve();
    await Promise.resolve();

    expect(callService).toHaveBeenCalledWith("verisure_owa", "set_auto_force_arm", {
      entity_id: ENTITY,
      enabled: false,
    });
  });

  it("ignores label clicks and duplicate toggles while busy", async () => {
    let resolveCall;
    const callService = vi.fn(
      () =>
        new Promise((resolve) => {
          resolveCall = resolve;
        }),
    );
    const hass = makeHass({ callService });
    const box = new AutoForceTickBox();
    box.update({ entityId: ENTITY, stateObj: stateOf({ autoForceArmActive: false }), hass });

    box.label.click();
    box.label.click();
    expect(box.checkbox.disabled).toBe(true);
    expect(callService).toHaveBeenCalledOnce();

    resolveCall();
    await Promise.resolve();
    await Promise.resolve();
    expect(box.checkbox.disabled).not.toBe(true);
  });

  it("reverts checkbox and notifies on service rejection", async () => {
    const callService = vi.fn().mockRejectedValue(new Error("boom"));
    const hass = makeHass({ callService });
    const box = new AutoForceTickBox();
    box.update({ entityId: ENTITY, stateObj: stateOf({ autoForceArmActive: false }), hass });
    const notified = vi.fn();
    box.field.addEventListener("hass-notification", notified);

    box.checkbox.checked = true;
    box.checkbox.dispatchEvent(new Event("change"));
    await Promise.resolve();
    await Promise.resolve();

    expect(box.checkbox.checked).toBe(false);
    expect(box.checkbox.disabled).not.toBe(true);
    expect(notified).toHaveBeenCalledOnce();
  });

  it("resets optimistic tick when switching to another alarm with the same server state", () => {
    let resolveToggle;
    const callService = vi.fn(
      () =>
        new Promise((resolve) => {
          resolveToggle = resolve;
        }),
    );
    const hass = makeHass({ callService });
    const box = new AutoForceTickBox();

    // Tick A optimistically (server still reports false), then switch to B (also false).
    box.update({ entityId: ENTITY, stateObj: stateOf({ autoForceArmActive: false }), hass });
    box.label.click();
    expect(box.checkbox.checked).toBe(true);

    box.update({
      entityId: OTHER,
      stateObj: stateOf({ entityId: OTHER, autoForceArmActive: false }),
      hass,
    });
    expect(box.checkbox.checked).toBe(false);
    resolveToggle();
  });

  it("resets optimistic untick and ignores stale rejection after switching alarms", async () => {
    let rejectToggle;
    const callService = vi.fn(
      () =>
        new Promise((_, reject) => {
          rejectToggle = reject;
        }),
    );
    const hass = makeHass({ callService });
    const box = new AutoForceTickBox();

    // Untick A optimistically (server still reports true), then switch to B (also true).
    box.update({ entityId: ENTITY, stateObj: stateOf({ autoForceArmActive: true }), hass });
    box.label.click();
    expect(box.checkbox.checked).toBe(false);

    box.update({
      entityId: OTHER,
      stateObj: stateOf({ entityId: OTHER, autoForceArmActive: true }),
      hass,
    });
    expect(box.checkbox.checked).toBe(true);

    // Rejecting A's in-flight toggle must not overwrite B's checkbox.
    box.update({
      entityId: OTHER,
      stateObj: stateOf({ entityId: OTHER, autoForceArmActive: false }),
      hass,
    });
    expect(box.checkbox.checked).toBe(false);
    rejectToggle(new Error("stale"));
    await Promise.resolve();
    await Promise.resolve();
    expect(box.checkbox.checked).toBe(false);
  });

  it("switching alarms while a toggle is in flight unlocks the new alarm and ignores stale completion", async () => {
    const pending = [];
    const callService = vi.fn(
      () =>
        new Promise((resolve, reject) => {
          pending.push({ resolve, reject });
        }),
    );
    const hass = makeHass({ callService });
    const box = new AutoForceTickBox();
    const notified = vi.fn();
    box.field.addEventListener("hass-notification", notified);

    box.update({ entityId: ENTITY, stateObj: stateOf({ autoForceArmActive: false }), hass });
    box.label.click();
    expect(box.checkbox.disabled).toBe(true);

    // Switching to another alarm must clear the in-flight lock from the first alarm.
    box.update({
      entityId: OTHER,
      stateObj: stateOf({ entityId: OTHER, autoForceArmActive: false }),
      hass,
    });
    expect(box.checkbox.disabled).toBe(false);
    expect(box.checkbox.checked).toBe(false);

    // Start a second toggle on OTHER.
    box.label.click();
    expect(callService).toHaveBeenCalledTimes(2);
    expect(callService).toHaveBeenLastCalledWith("verisure_owa", "set_auto_force_arm", {
      entity_id: OTHER,
      enabled: true,
    });
    expect(box.checkbox.disabled).toBe(true);

    // Stale rejection from ENTITY must neither toast nor unlock OTHER's toggle.
    pending[0].reject(new Error("stale error"));
    await Promise.resolve();
    await Promise.resolve();
    expect(notified).not.toHaveBeenCalled();
    expect(box.checkbox.checked).toBe(true);
    expect(box.checkbox.disabled).toBe(true);

    // Completing OTHER's own request unlocks it normally.
    pending[1].resolve();
    await Promise.resolve();
    await Promise.resolve();
    expect(box.checkbox.disabled).toBe(false);
  });

  it("update() without a state hides the box and follows the given alarm", () => {
    const hass = makeHass();
    const box = new AutoForceTickBox();
    box.update({ entityId: ENTITY, stateObj: stateOf({ autoForceArmActive: true }), hass });
    expect(box.field.hidden).toBe(false);

    expect(box.update({ entityId: ENTITY, stateObj: null, hass })).toBe(false);
    expect(box.field.hidden).toBe(true);
    expect(box.entityId).toBe(ENTITY);

    expect(box.update({ entityId: null, stateObj: null, hass })).toBe(false);
    expect(box.entityId).toBe(null);
  });

  it("update() with keepWithoutState keeps the last alarm and its look when there is no state", () => {
    const hass = makeHass();
    const box = new AutoForceTickBox();
    box.update({ entityId: ENTITY, stateObj: stateOf({ autoForceArmActive: true }), hass });
    const allowed = vi.fn(() => true);

    expect(
      box.update({ entityId: undefined, stateObj: null, hass, allowed, keepWithoutState: true }),
    ).toBe(true);
    expect(box.entityId).toBe(ENTITY);
    expect(box.ticked).toBe(true);
    expect(box.field.hidden).toBe(false);
    expect(allowed).not.toHaveBeenCalled();
  });

  it("skips redundant calls when entityId or callService is missing", () => {
    const box = new AutoForceTickBox();
    box.update({ entityId: null, stateObj: stateOf(), hass: makeHass({ callService: undefined }) });
    box.checkbox.checked = true;
    box.checkbox.dispatchEvent(new Event("change"));
    expect(box.checkbox.disabled).not.toBe(true);
  });
});

describe("non-open arming exception details", () => {
  it("normalizes arm_exception_details and falls back cleanly", () => {
    expect(armExceptionDetails()).toEqual([]);
    expect(armExceptionDetails({ attributes: { arm_exception_details: "invalid" } })).toEqual([]);
    expect(
      armExceptionDetails({
        attributes: {
          arm_exception_details: [
            null,
            { alias: "Saln1", statuses: ["battery_low", "supervision"] },
            { statuses: [] },
          ],
        },
      }),
    ).toEqual([
      { alias: "Saln1", statuses: ["battery_low", "supervision"] },
      { alias: "unknown", statuses: [] },
    ]);
  });

  it("renders localized non-open headings and reason labels for forceable and non-forceable panels", () => {
    const alertEn = document.createElement("verisure-owa-arm-exception-alert");
    alertEn.update({
      hass: makeHass({ language: "en" }),
      entityId: ENTITY,
      stateObj: {
        entity_id: ENTITY,
        attributes: {
          arm_exception_active: true,
          force_arm_available: true,
          arm_exceptions: ["Saln1"],
          arm_exception_details: [
            { alias: "Saln1", device_type: "QR", statuses: ["battery_low", "supervision"] },
          ],
        },
      },
    });
    expect(alertEn.shadowRoot.querySelector(".force-title").textContent).toBe(
      "Sensor exception(s) — arm anyway?",
    );
    expect(alertEn.shadowRoot.querySelector("li").textContent).toBe(
      "Saln1 (Low battery, Supervision)",
    );

    const alertEs = document.createElement("verisure-owa-arm-exception-alert");
    alertEs.update({
      hass: makeHass({ language: "es" }),
      entityId: ENTITY,
      stateObj: {
        entity_id: ENTITY,
        attributes: {
          arm_exception_active: true,
          force_arm_available: false,
          arm_exceptions: ["Saln1"],
          arm_exception_details: [
            { alias: "Saln1", device_type: "QR", statuses: ["battery_low", "supervision"] },
          ],
        },
      },
    });
    expect(alertEs.shadowRoot.querySelector(".force-title").textContent).toBe(
      "Aviso(s) en sensor(es) — resuélvalos antes de armar",
    );
    expect(alertEs.shadowRoot.querySelector("li").textContent).toBe(
      "Saln1 (Batería baja, Supervisión)",
    );
  });
});
