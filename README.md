# Verisure OWA

[![Marketplace or HACS](https://img.shields.io/badge/Marketplace%20or%20HACS-Default-blue.svg)](#installation)
[![GitHub Release](https://img.shields.io/github/v/release/guerrerotook/securitas-direct-new-api)](https://github.com/guerrerotook/securitas-direct-new-api/releases)
[![Active Installations](https://img.shields.io/badge/dynamic/json?url=https://analytics.home-assistant.io/custom_integrations.json&label=Active%20Installations&query=$.securitas.total&color=blue)](https://analytics.home-assistant.io/)
[![License: Apache 2.0](https://img.shields.io/github/license/guerrerotook/securitas-direct-new-api?color=blue)](LICENSE)

A Home Assistant integration for **Verisure** (formerly Securitas Direct in some markets), supporting Argentina, Brazil, Chile, France, Ireland, Italy, Peru, Portugal, Spain, and the United Kingdom.

> **Upgrading from a previous version?** See [CHANGES.md](./CHANGES.md) for what's new and the breaking changes in this release.

## What's included

Full alarm control: the mappings between HA's five buttons (Home/Away/Night/Vacation/Custom) and your Verisure modes are yours to set. Optional local PIN. If your install has multiple circuits, you can opt into a dedicated sub-panel for each (Interior, Perimeter, Annex).

Smart locks, with optional auto-lock when you arm and auto-disarm when you unlock from HA. Cameras with on-demand capture and full-resolution images. Sentinel temperature/humidity/air-quality sensors. A connectivity diagnostic for the panel itself.

Bundled Lovelace UI: Tile open-sensor feature, camera card, activity-log card, and an alarm card, alarm badge and [Mushroom](https://github.com/piitaya/lovelace-mushroom) chip (deprecated — see [Replacing the deprecated alarm card, badge and chip](#replacing-the-deprecated-alarm-card-badge-and-chip)).

The activity log mirrors what you see in the Verisure app — arm/disarm, intrusions, image requests, power events — surfaced as an event entity, a sensor, a card, and an event bus. Actions you take from HA are tagged with the real HA user and deduplicated against the panel's later echo, so automations fire once.

Multiple installations per account work out of the box. 2FA is handled at setup. Your password isn't stored unless you choose to keep it: by default it is used once to get a saved sign-in, then discarded. See [How signing in works](#how-signing-in-works).

## Supported Countries

| Code | Country       | 
| ---- | ------------- | 
| AR   | Argentina     | 
| BR   | Brazil        | 
| CL   | Chile         | 
| ES   | Spain         | 
| FR   | France        | 
| GB   | United Kingdom| 
| IE   | Ireland       | 
| IT   | Italy         | 
| PE   | Peru          | 
| PT   | Portugal      | 

## Installation

[![Open your Home Assistant instance and open this repository.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=guerrerotook&repository=securitas-direct-new-api)

This link works on every Home Assistant version. It opens the Marketplace on 2026.11 or newer, and HACS on 2026.10 or older.

### Home Assistant 2026.11 or newer

Verisure OWA is in the **Marketplace**, which comes with Home Assistant, so there is nothing else to install first.

1. Go to **Settings > Marketplace**. The first time you open it, Home Assistant warns you that community projects are not reviewed by the Home Assistant project, and you need to accept that before you can install anything.
2. Search for **Verisure OWA** and open it.
3. Select **Install**. The setup page normally opens when the installation finishes. If it doesn't, restart Home Assistant.

### Home Assistant 2026.10 or older

Verisure OWA is in the **HACS** default list.

1. [Install HACS](https://www.hacs.xyz/docs/use/download/download/) if you don't have it already.
2. Open the HACS dashboard in Home Assistant.
3. Search for **Verisure OWA**.
4. Click download, then restart Home Assistant.

## Setup

Go to **Settings → Integrations → Add Integration** and search for **Verisure OWA**.

![Setup](./docs/images/setup.png)

The wizard handles login (with SMS 2FA if your account uses it), picks an installation if your account has more than one, walks through PIN / notifications / sub-panel options, and lets you map each HA alarm button to a Verisure mode. Repeat the flow once per installation if you have several. Locks and cameras are discovered in the background — the **Lock automation** screen appears under **Configure** once they're registered.

The sign-in screen has a **Keep my password** tick box, off by default. Read [How signing in works](#how-signing-in-works) before you tick it: it decides what happens when Verisure refuses the saved sign-in, and it stores your password unencrypted.

### Naming: `securitas` vs `verisure_owa`

The integration's HA domain is `securitas` for historical reasons, but every service, event, and card name is also registered under `verisure_owa.*` / `verisure_owa_*` — use that form when you write new automations. Old `securitas.*` automations keep working. See [`docs/FUTURE_MIGRATION_PLAN.md`](docs/FUTURE_MIGRATION_PLAN.md) for why this is unresolved.

## How signing in works

You type your Verisure password once, at setup. The integration uses it to get a *saved sign-in* from Verisure, a long-lived token that lets it reconnect without the password, and then discards the password, unless you tick **Keep my password** (see [Keeping your password](#keeping-your-password)). From then on the integration renews the saved sign-in by itself, so most people never have to sign in again.

### When Verisure refuses the saved sign-in

Now and then Verisure refuses to renew the saved sign-in, sometimes for hours, while its own app keeps working. This is often a temporary problem at Verisure, so the integration doesn't give up: it keeps trying every few minutes, and your devices show as unavailable in the meantime. Any error Verisure sends back about the renewal itself counts as a refusal. Verisure's own timeouts and server errors don't: those are ordinary outages, and the integration simply retries.

When the refusals have lasted 15 minutes, a notice in **Settings → Repairs** titled **Verisure keeps refusing the saved sign-in** tells you. You can wait for Verisure to recover, or fix it yourself straight away: go to **Settings → Devices & services → Verisure OWA**, open the three-dot menu on the entry, choose **Reconfigure** and enter your password. The integration gets a fresh saved sign-in and reloads, and your entities and settings stay as they are. The notice clears itself once a renewal or a sign-in works.

This is different from Verisure rejecting the saved sign-in outright, for example once it has expired. Then there is nothing to wait for: if you keep your password, the integration signs in with it straight away; otherwise it asks you to sign in again at once.

### When Home Assistant can't reach Verisure

A second notice, **Home Assistant can't reach Verisure**, appears when no request to Verisure has worked for an hour. It isn't about signing in, and signing in again won't fix it: either Verisure is down or Home Assistant can't get online. Check that the Verisure app works and that Home Assistant has an internet connection. The integration keeps trying, and the notice clears itself as soon as a request to Verisure works. If the Verisure app works and the notice stays, please [open an issue](https://github.com/guerrerotook/securitas-direct-new-api/issues) with your log.

You won't see it while the refusal notice or a request to sign in again is showing, because those already explain why nothing works.

### Keeping your password

The setup, sign-in-again and **Reconfigure** screens have a tick box, **Keep my password so the integration can sign in again by itself**. It is off by default.

With it ticked, the integration doesn't wait out a refusal. As soon as Verisure refuses the saved sign-in, it signs in with your password instead, and it does the same after a restart. Usually you won't notice anything happened.

The cost is that your password is stored **unencrypted** in Home Assistant's configuration files, and so in every backup of them. Anyone who can read those files or a backup can read your Verisure password, and with it use the Verisure app or website as you. Without the tick, Home Assistant keeps only the saved sign-in. It is not your password, so it is no use anywhere else you use that password.

Tick it if a long disconnection would cost you more than that risk: a holiday home where nobody can sign in again for days, say, or automations that must be able to arm the alarm. Leave it off if other people can read your Home Assistant files or backups, if your backups go somewhere you don't control, or if you use the same password anywhere else.

If Verisure rejects the kept password (because you changed it, the account is blocked, or Verisure wants an SMS code), the integration stops using it straight away, since Verisure can block an account after repeated failed sign-ins. It removes the password from storage and asks you to sign in again. The box stays ticked, so the password you type then is the one kept. A problem at Verisure's end during that sign-in doesn't count: the password stays and the integration tries again later.

If you have several installations on one Verisure account, they share one sign-in, and if any of them keeps the password, that shared sign-in can use it. Adding another installation of an account that is already set up, with the box ticked, checks the password by signing in with it.

#### Turning it off

There are two ways, and both delete the stored password at once:

- **Reconfigure** from the entry's three-dot menu: untick the box and sign in.
- **Configure** on the entry: while the box is ticked, the settings screen has a **Sign-in** section with the same tick box. Untick it and finish the dialog. This doesn't sign in, so it works even while Home Assistant can't reach Verisure.

To keep your password again later, use **Reconfigure**, where you type it. With several installations on one account, untick it on each of them to stop the shared sign-in using it.

## Options

After setup, change settings via **Settings → Integrations → Verisure OWA → Configure**. The dialog walks you through three screens — or four if you have locks: a settings page, the [alarm state mappings](#alarm-state-mappings), and (when locks are present) the [lock automation](#lock-automations) page.

![Options](./docs/images/options.png)

### Settings

| Section | Option | Default | Description |
| ------- | ------ | ------- | ----------- |
| **PIN code for disarming** | PIN code | _(empty)_ | Optional local PIN for the HA alarm panel. This PIN is **not** sent to Verisure — it only protects the panel in Home Assistant. Numeric or alphanumeric. Only a hash of it is stored, so the field shows `●●●●●●●●` once a PIN is set rather than the PIN itself — see [How the PIN is stored](#how-the-pin-is-stored). |
| | Require PIN to arm | No | When enabled, the PIN is also required to arm (not just disarm). No effect if no PIN is set. |
| | Require PIN for lock operations | No | When enabled, the same local PIN must be supplied on every lock, unlock, or open call for any smart lock on this installation — **including from your own automations and scripts, which will fail until they pass a `code`**. No effect if no PIN is set. The integration's own [auto-lock-on-arm and auto-disarm-on-unlock](#lock-automations) automations are unaffected. See [Requiring a PIN for lock operations](#requiring-a-pin-for-lock-operations). |
| | Read-only mode | No | Follow the alarm without being able to act on it: the integration never arms, disarms, locks, unlocks or takes pictures for this installation. See [Read-only mode](#read-only-mode). |
| **Force-arm notifications** | Notify service | _(none)_ | A `notify` service to call when arming is blocked. Pick a mobile app notify service to receive an actionable notification with **Force Arm** and **Cancel** buttons. |
| | Built-in force-arm notifications | Yes | When enabled (default), the integration creates persistent and mobile notifications when arming is blocked. Disable to handle the `verisure_owa_arming_exception` event from your own automations. See [Force Arming (advanced)](#force-arming-advanced). |
| | Offer an auto-force-arm tick box in the alarm controls | No | Off by default. When enabled, the alarm's More Info dialog and a [Tile card](#tile-card) with **Alarm modes** and the **Verisure OWA Open Sensors** feature (and the deprecated alarm card) show an **"Automatically force-arm past sensor exceptions"** tick box; ticking it turns on a server-side setting persisted per installation (without reloading) and synced across all screens, voice assistants, and automations (also toggleable via `verisure_owa.set_auto_force_arm`). When on, any arm that hits a forceable exception — open doors/windows, low battery, or supervision warnings — retries once with force automatically inside the integration instead of waiting for confirmation. Leave off where your panel doesn't support force-arming (Spain has been observed). See [Auto-force-arm tick box](#auto-force-arm-tick-box). |
| **Additional sub-panels** _(only when supported)_ | Enable Perimeter-only panel | No | Adds a `<alias> Perimeter` alarm panel that controls the perimeter circuit only. Visible only on installations with perimeter sensors. |
| | Enable Annex-only panel | No | Adds an `<alias> Annex` alarm panel that controls the annex circuit only. Visible only on installations with an annex zone. |
| | Enable Interior-only panel | No | Adds an `<alias> Interior` alarm panel that controls the interior circuit only. Visible whenever any sibling circuit is supported. |
| **Activity Log and Events** | Poll the activity log once per minute in the background | No | Off by default: the log refreshes on demand from the card, and remote events (someone arming at the panel, an intrusion, a power cut) don't fire on the `verisure_owa_activity` bus. Turn it on if you want every event to fire — see [How often it refreshes](#how-often-it-refreshes). |
| **Sign-in** _(only while the box is ticked)_ | Keep my password so the integration can sign in again by itself | Yes | Untick and save to delete the stored password at once, without signing in. To keep it again, use **Reconfigure**. See [Keeping your password](#keeping-your-password). |
| **Advanced** _(collapsed)_ | Update scan interval | 120s | How often the integration checks the alarm status. Set to 0 to disable automatic polling. |
| | Delay between API requests | 2s | Minimum gap between consecutive API requests. Higher values reduce the risk of WAF rate limiting. |
| | Operation poll timeout | 120s | How long to wait for the panel to confirm an arm/disarm action before treating it as accepted-but-unconfirmed (range 60–300s). Raise this if arm/disarm operations log `not confirmed within timeout` warnings. |

### How the PIN is stored

Your PIN is stored as a one-way hash, never as plain text, so a config backup or a support request can't disclose it. The integration can check a PIN you type against the stored hash, but it can't read the PIN back out — not even to show it to you.

That's why the field can't be pre-filled with your actual PIN. When one is already set it shows a fixed `●●●●●●●●` mask instead, and what you do with that mask decides what happens:

| In the PIN field | Result |
| ---------------- | ------ |
| Leave `●●●●●●●●` untouched | Keeps your current PIN |
| Clear the field | Removes the PIN entirely |
| Type something else | Replaces it with what you typed |

The mask is always eight characters regardless of how long your PIN really is. If you forget your PIN there's no way to recover it — clear the field and set a new one.

Upgrading from an earlier version migrates any existing plain-text PIN to a hash automatically, with nothing for you to do.

### If the built-in cards never ask for the PIN

If you've set a PIN but Home Assistant's own alarm card, Tile, badge, Mushroom chip or More Info dialog arms or disarms without ever prompting for it, check the **Default code** field on the alarm entity (**Settings → Devices & services → Entities → _your alarm_ → ⚙️**) and leave it **empty**. If it's filled in, Home Assistant substitutes it on every arm/disarm call and never prompts you — so if it matches your PIN the prompt silently disappears, and if it doesn't match, every arm/disarm fails with an _invalid PIN_ error and no way to enter the right one. Clearing the field is the way back. (The [custom alarm card](#custom-alarm-card) is unaffected: it runs its own PIN keypad and ignores this setting.)

This is the same Home Assistant setting that trips up smart locks — see [the equivalent lock note](#requiring-a-pin-for-lock-operations). Note also that arming only prompts when you've turned on **Require PIN to arm**; disarming prompts whenever a PIN is set.

### Read-only mode

Tick **Read-only mode** if you only want Home Assistant to *follow* the alarm, for example to turn other things on or off when someone arms or disarms at the keypad or in the Verisure app, and never to act on it.

With it on, for that installation:

- The alarm panels show no arm buttons. As they offer no arm modes, Home Assistant itself refuses the standard arm actions: arming a named panel reports that the panel does not support the action, and arming with `entity_id: all` skips the panel without an error. Disarming, and the integration's **Force arm** action, fail with a *read-only mode* error, from anywhere in Home Assistant (dashboards, automations, scripts, voice assistants).
- Smart locks still show whether they are locked, but lock and unlock fail with the same error, **Open** is not offered, and the integration's own [auto-lock on arm](#lock-automations) does not run.
- Cameras still show the latest pictures, but **Capture image** fails, and the deprecated **Capture** button is not created.
- The alarm state, the activity log, the activity `event` entity and the `verisure_owa_activity` events work as usual, so automations triggered by arming and disarming keep working.

The integration enforces this where it talks to Verisure, not only in the entities: for a read-only installation it sends Verisure only requests that read, so nothing that goes through this entry can arm or disarm it, whatever asks. The option applies to the entry it is set on. Another entry for the same installation, such as one that signs in with a different Verisure login, has its own switch, so turn it on there too.

Read-only mode limits Home Assistant, not your Verisure account. The integration still keeps a sign-in to your account, which could arm or disarm outside Home Assistant, so keep your Home Assistant backups private as before. Anyone who can change the integration's options can also turn read-only mode off.

## Alarm State Mappings

Verisure supports several alarm modes, but Home Assistant's alarm panel only has five buttons: **Home**, **Away**, **Night**, **Vacation**, and **Custom Bypass**. This integration lets you choose which Verisure mode each button activates.

![Alarm State Mapping](./docs/images/state-mappings.png)

### Available Modes

| Mode                              | Description                                              |
| --------------------------------- | -------------------------------------------------------- |
| Partial Day                       | Interior sensors armed (daytime)                         |
| Partial Night                     | Interior sensors armed (nighttime)                       |
| Total                             | All interior sensors armed                               |
| Perimeter only                    | External/outdoor sensors only                            |
| Partial Day + Perimeter           | Daytime interior + external sensors                      |
| Partial Night + Perimeter         | Nighttime interior + external sensors                    |
| Total + Perimeter                 | All interior + external sensors                          |
| Annex only                        | Annex armed, main alarm disarmed                         |
| Partial Day + Annex               | Daytime interior + annex                                 |
| Partial Night + Annex             | Nighttime interior + annex                               |
| Total + Annex                     | All interior + annex                                     |
| Perimeter + Annex                 | External sensors + annex                                 |
| Partial Day + Perimeter + Annex   | Daytime interior + external sensors + annex              |
| Partial Night + Perimeter + Annex | Nighttime interior + external sensors + annex            |
| Total + Perimeter + Annex         | All interior + external sensors + annex                  |

You only see the modes your installation actually supports. A standard install gets the four interior modes; perimeter installations get the four perimeter combinations on top, annex installations the four annex combinations, and an install with both gets all sixteen. Leave a mapping blank to hide that HA button.

The mapping works both ways: when Verisure reports "Total + Perimeter" and you've mapped that to **Away**, the panel shows Armed Away. Switching between modes (Armed Home → Armed Away + Perimeter → Disarmed, etc.) is sorted out for you.

> **Note:** Your country may only support a single Partial mode, rather than Partial Day and Partial Night. If so, use Partial Day.

### Defaults

| HA Button | Standard      | Perimeter installs |
| --------- | ------------- | ------------------ |
| Home      | Partial Day   | Partial Day        |
| Away      | Total         | Total + Perimeter  |
| Night     | Partial Night | Partial Night      |
| Custom    | _(blank)_     | Perimeter only     |
| Vacation  | _(blank)_     | _(blank)_          |

### When the panel sits in an unmapped state

If the alarm enters a Verisure state you haven't mapped (e.g. perimeter is armed from a physical keypad but you haven't mapped a HA button to it), the entity shows as **Custom Bypass**. To resolve, add a mapping or enable the relevant capability. To check which status code is being reported, [enable debug logging](#reporting-issues). If the code is one the integration doesn't recognise at all, you don't need debug logging: a notice in **Settings → Repairs** names it.

## Sub-panels

The default setup gives you one alarm panel per installation: `<alias> Main`, driven by the Home / Away / Night / Vacation / Custom mappings. That works for almost everyone.

If your installation has more than one alarm circuit (interior, perimeter, annex), you can opt into a dedicated panel for each circuit under **Configure**:

- **Interior-only** (`<alias> Interior`) — Home / Away / Night / Disarmed.
- **Perimeter-only** (`<alias> Perimeter`) — Armed Away / Disarmed. Only offered when perimeter sensors are detected.
- **Annex-only** (`<alias> Annex`) — Armed Away / Disarmed. Only offered when an annex zone is detected.

The Interior toggle appears whenever any sibling circuit exists; otherwise the main panel already does the same job. If perimeter or annex isn't detected automatically, [enable debug logging](#reporting-issues) and share the `capability detection for ...` line in a bug report.

If you expose entities to a voice assistant, remember each new sub-panel is a separate entity — exposing all of them to voice tends to make commands ambiguous. A common pattern is to enable all sub-panels for dashboards but expose only the main panel to voice.

## Native Alarm More Info

Every alarm panel from the integration automatically extends Home Assistant's
standard **More Info** dialog. No dashboard card or YAML configuration is
required: open the entity from an HA Alarm card, Tile, Badge, entity row, or
device page and the normal HA alarm modes and PIN controls remain in place.
When arming is blocked, the dialog adds the affected sensor names below those
controls. **Force Arm** appears only when that panel explicitly permits it;
otherwise the dialog shows the sensors and a **Cancel** action so they can be
closed before retrying. When the
[auto-force-arm tick box](#auto-force-arm-tick-box) is enabled, the dialog also
shows it below the arm controls.

Home Assistant's **Alarm panel card** (the keypad card) can't be extended, so it
has no tick box of its own; use the More Info dialog it opens, or a
[Tile card](#tile-card) with **Alarm modes** and the **Verisure OWA Open
Sensors** feature.

## Tile Card

The stock Tile Card can keep its native **Alarm modes** controls and show the
same open-sensor warning inline. In the Tile editor, add the
**Verisure OWA Open Sensors** feature after **Alarm modes**. The warning stays
hidden until an arm attempt is rejected, then lists every affected zone inside
the Tile. On panels that permit forcing it also offers **Force Arm**; Spanish
panels that report `allowForcing: false` show only the close-and-retry warning.

When the [auto-force-arm tick box](#auto-force-arm-tick-box) is enabled and the
Tile also has **Alarm modes**, the feature shows the tick box while the alarm is
disarmed. The open-sensor warning takes its place after a blocked arm. A Tile
without **Alarm modes** shows no tick box: it has no arm buttons.

The equivalent YAML is:

```yaml
type: tile
entity: alarm_control_panel.my_alarm
features_position: bottom
features:
  - type: alarm-modes
  - type: custom:verisure-owa-arm-exception
```

The sensor list is the snapshot Verisure returns after a failed arm attempt,
not a live view of every contact before arming.

## Replacing the deprecated alarm card, badge and chip

Home Assistant's own dashboard elements now show open sensors and offer Force Arm through the [native More Info dialog](#native-alarm-more-info), so the integration's custom alarm card, badge and Mushroom chip are **deprecated** and will be removed in a future release. They keep working until then. The alarm card shows a notice you can close, and the Home Assistant log shows a warning naming the dashboard each one is used on.

| If you use | Replace it with |
| --- | --- |
| **Verisure OWA Alarm Card** | A [Tile card](#tile-card) with the **Alarm modes** and **Verisure OWA Open Sensors** features, which lists the blocking sensors, offers Force Arm and shows the [auto-force-arm tick box](#auto-force-arm-tick-box) inside the Tile. Home Assistant's **Alarm panel card** also works: the More Info dialog opened from it offers Force Arm and the tick box. |
| **Verisure OWA Alarm Badge** | Home Assistant's own Entity badge for the alarm. Tapping it opens More Info. Unlike the custom badge, it does not switch to a warning icon when arming is blocked. |
| **Mushroom chip** (`type: verisure-owa-alarm`) | Mushroom's own alarm chip, `type: alarm-control-panel`. |

## Custom Alarm Card

> [!WARNING]
> Deprecated: see [Replacing the deprecated alarm card, badge and chip](#replacing-the-deprecated-alarm-card-badge-and-chip).

The custom alarm card (`verisure-owa-alarm-card`) surfaces the force-arm warning and buttons inline when arming is blocked.

|                   Disarmed                   |                   Armed (Home)                   |                   Custom Mapping                    |
| :------------------------------------------: | :----------------------------------------------: | :-------------------------------------------------: |
| ![Disarmed](./docs/images/card-disarmed.png) | ![Armed Home](./docs/images/card-armed-home.png) | ![All Modes](./docs/images/card-custom-mapping.png) |

|                PIN Keypad                 |                   Force Arm                    |
| :---------------------------------------: | :--------------------------------------------: |
| ![PIN Keypad](./docs/images/card-pin.png) | ![Force Arm](./docs/images/card-force-arm.png) |

- **Dynamic arm buttons** — only the modes you've mapped are shown.
- **PIN keypad** — appears automatically when you've configured a PIN. Numeric codes get a numeric keypad; alphanumeric codes get a text input. The keypad on arm only appears if you've enabled "Require PIN to arm".
- **Force-arm UI** — when arming is blocked, the card shows the affected sensors with inline **Force Arm** / **Cancel** buttons.
- **Auto-force-arm tick box** _(opt-in)_ — when [enabled in the settings](#settings), the card shows a tick box to force-arm past sensor exceptions automatically. See [Auto-force-arm tick box](#auto-force-arm-tick-box).
- **Theme-aware** — works correctly in both light and dark mode.

To add it, click **Add Card → Search for "Verisure OWA Alarm Card"** and pick your alarm panel entity.

### Badge

> [!WARNING]
> Deprecated: use Home Assistant's own Entity badge. See [Replacing the deprecated alarm card, badge and chip](#replacing-the-deprecated-alarm-card-badge-and-chip).

A compact native-style dashboard badge for the badges row. By default it shows the alarm state beside a state-specific shield icon; an amber warning triangle replaces the icon when arming is blocked by open sensors. Tap to open Home Assistant's native More Info dialog, where Home Assistant owns the alarm modes and PIN entry. Hold and double-tap can use the supported dashboard actions described under [Gesture Actions](#gesture-actions).

Add it via **Add Badge → "Verisure OWA Alarm Badge"** and pick your alarm panel entity. Its lightweight visual editor uses Home Assistant's native **Content** and **Interactions** selectors: configure the name, color, icon or entity picture; choose whether to show the name, state and icon; select state attributes to display; choose the time format for timestamp content; and configure tap, hold and double-tap actions.

### Mushroom Chip

> [!WARNING]
> Deprecated: use Mushroom's own `alarm-control-panel` chip. See [Replacing the deprecated alarm card, badge and chip](#replacing-the-deprecated-alarm-card-badge-and-chip).

For a [Mushroom Chips Card](https://github.com/piitaya/lovelace-mushroom), use `type: verisure-owa-alarm`. Same icon and colors as the badge in a Mushroom-compatible pill. Tap opens the native More Info dialog; hold and double-tap are configured in YAML — see [Gesture Actions](#gesture-actions) below.

```yaml
type: custom:mushroom-chips-card
chips:
  - type: verisure-owa-alarm
    entity: alarm_control_panel.my_alarm
```

### Gesture Actions

All three variants — card, badge, chip — support configurable tap, hold, and double-tap actions. The card has its integration-specific action editor. The Badge uses Home Assistant's native action selectors, and the chip is YAML-only. On update, older Badge and Chip YAML containing `arm_or_disarm` is interpreted as native More Info, so Home Assistant owns mode selection and PIN entry.

![Gesture Actions](./docs/images/card-gestures.png)

| Action     | Badge default  | Chip default   | Card default |
| ---------- | -------------- | -------------- | ------------ |
| Tap        | Open More Info | Open More Info | _(none)_     |
| Hold       | _(none)_       | _(none)_       | _(none)_     |
| Double-tap | _(none)_       | _(none)_       | _(none)_     |

The Badge offers the Home Assistant **More Info**, **Navigate**, **Perform action** and **None** actions. It intentionally does not offer **Toggle**: alarm panels do not have `turn_on` / `turn_off` actions and require a specific arm mode. Use **More Info** for the native alarm controls, supported modes and PIN entry.

#### Using the Badge with native alarm controls

This describes the deprecated **Verisure OWA Alarm Badge**. For new dashboards use Home Assistant's own Entity badge instead, which opens the same More Info dialog — see [Replacing the deprecated alarm card, badge and chip](#replacing-the-deprecated-alarm-card-badge-and-chip).

With the existing Badge:

1. Leave **Tap action** at its default, **More Info**.
2. Tap the Badge and choose an available arm mode, or **Disarm**, in Home Assistant's native dialog.
3. If an arm attempt is blocked, the same dialog adds the affected sensor names and, when allowed by the panel, **Force Arm**.

Home Assistant selects the supported modes and owns the code prompt, so this also works when the alarm requires a PIN.

#### Using a fixed direct action

For an explicit shortcut, open **Interactions**, set **Hold action** or **Double tap action** to **Perform action**, choose the alarm action, and select the alarm entity as its target. For example, this configuration holds to arm Away and double-taps to disarm:

```yaml
type: custom:verisure-owa-alarm-badge
entity: alarm_control_panel.my_alarm
tap_action:
  action: more-info
hold_action:
  action: perform-action
  perform_action: alarm_control_panel.alarm_arm_away
  target:
    entity_id: alarm_control_panel.my_alarm
double_tap_action:
  action: perform-action
  perform_action: alarm_control_panel.alarm_disarm
  target:
    entity_id: alarm_control_panel.my_alarm
```

Other fixed arm actions are `alarm_control_panel.alarm_arm_home`, `alarm_control_panel.alarm_arm_night`, `alarm_control_panel.alarm_arm_vacation` and `alarm_control_panel.alarm_arm_custom_bypass`, when advertised by the entity. A direct **Perform action** is fixed; it does not automatically switch between arm and disarm. If a code is required, use More Info instead of storing the code in dashboard YAML.

#### Migrating a Badge or Chip from `arm_or_disarm`

The legacy action selected an arm or disarm service from the current alarm state:

```yaml
type: custom:verisure-owa-alarm-badge
entity: alarm_control_panel.my_alarm
hold_action:
  action: arm_or_disarm
  arm_state: arm_away
```

There is no equivalent conditional action in Home Assistant's native dashboard actions. The recommended migration is to let More Info select the appropriate mode and handle PIN entry:

```yaml
type: custom:verisure-owa-alarm-badge
entity: alarm_control_panel.my_alarm
tap_action:
  action: more-info
hold_action:
  action: none
```

The integration performs this migration at runtime after the update, so old Badge and Chip configurations immediately open More Info instead of the removed custom PIN dialog. To persist the new YAML, open an existing Badge in the visual editor and save it. The Chip is YAML-only, so replace its legacy action manually when convenient.

If direct shortcuts are still preferred, replace the conditional action with the two explicit `perform-action` gestures shown in [Using a fixed direct action](#using-a-fixed-direct-action). That variant does not open Home Assistant's PIN dialog, so use the More Info migration when the panel requires a code.

The standalone Alarm Card retains its existing integration-specific actions:

| Option   | Description                                                                                         |
| -------- | --------------------------------------------------------------------------------------------------- |
| None     | Do nothing.                                                                                         |
| Navigate | Navigate to a dashboard path. A path selector appears to choose the destination.                    |
| Arm      | Arm the alarm to a chosen state (Home, Away, Night, Custom, or Vacation). Only fires when disarmed. |
| Disarm   | Disarm the alarm. Only fires when armed.                                                            |

#### Chip YAML

```yaml
type: custom:mushroom-chips-card
chips:
  - type: verisure-owa-alarm
    entity: alarm_control_panel.my_alarm
    tap_action:
      action: more-info           # default — opens native More Info
    hold_action:
      action: perform-action
      perform_action: alarm_control_panel.alarm_arm_away
      target:
        entity_id: alarm_control_panel.my_alarm
    double_tap_action:
      action: navigate
      navigation_path: /lovelace/security
```

| Action         | YAML value                                                        |
| -------------- | ----------------------------------------------------------------- |
| None           | `action: none`                                                    |
| Open More Info | `action: more-info`                                               |
| Navigate       | `action: navigate` + `navigation_path: /path`                    |
| Perform action | `action: perform-action` + `perform_action: domain.service`       |

## Sentinel Sensors

If your installation includes Sentinel devices, the integration automatically creates temperature, humidity, and air quality sensors for each one.

## Door & Window Sensors

**This integration can't expose your individual door and window contacts as `binary_sensor` entities, and the reason is the API, not the integration.** It's the single most-requested feature ([#440](https://github.com/guerrerotook/securitas-direct-new-api/issues/440), [#545](https://github.com/guerrerotook/securitas-direct-new-api/issues/545)), so here is the full picture.

The Verisure OWA cloud API this integration talks to has no operation that returns each contact's open/closed state. The only place magnetic contacts show up at all is a list of **open or low-battery zones**, and the panel produces that list only when you **try to arm and a zone is in the way**. There is no "read all sensors" endpoint to poll, so there is nothing to build persistent contact entities from.

Two community pull requests tried anyway ([#532](https://github.com/guerrerotook/securitas-direct-new-api/pull/532), [#544](https://github.com/guerrerotook/securitas-direct-new-api/pull/544)) and both had to be closed. The contacts could sometimes be _discovered_, but every request for their state was rejected by the server with _"Unauthorized request for current capabilities"_, and where entities did appear their state never changed. On every system tested so far, the **Verisure app itself doesn't show live contact state** either — which is the giveaway that the data isn't available to the web/API layer at all.

### What you can see instead

When arming is blocked by an open door or window, the open zones _are_ reported to you — as a notification, in Home Assistant's [More Info dialog](#native-alarm-more-info) and [Tile card](#tile-card) (and on the deprecated alarm card), and in the `zones` field of the [`verisure_owa_arming_exception` event](#the-verisure_owa_arming_exception-event) (see [Force Arming](#force-arming-advanced)). But that is a **snapshot taken at the moment you arm**, not a live state you can automate on (e.g. "warn me if a window has been open for 10 minutes").

> [!NOTE]
> The `door_opened` / `door_closed` events in the [activity log](#activity-log) are a **smart lock's** door opening and auto-locking again — not a door/window contact sensor.

> [!NOTE]
> Home Assistant's built-in **Verisure** integration _does_ show contact sensors, but it talks to a different Verisure backend (MyPages), not the OWA GraphQL API used here. Which backend your account can use depends on your country, so the two integrations aren't interchangeable — having contact sensors in one doesn't mean they can appear in the other.

### If your app _does_ show live sensor state

Then the request we'd need exists for your account, and a capture would be genuinely useful. Open and close a sensor while recording a [HAR file](#har-file-for-tricky-bugs) and attach it to [#545](https://github.com/guerrerotook/securitas-direct-new-api/issues/545) so the operation can be identified. One constraint any fix has to respect: continuous full-status polling was removed deliberately because it drains the sensors' batteries and trips Verisure's firewall — so a real solution can't rely on frequent refreshes.

## Smart Locks

Smart door locks become lock entities you can operate from HA — multiple locks per installation, each with its own entity. If your lock supports latch hold-back, the entity also gets an **Open** action that unlatches the door without unlocking it.

### Requiring a PIN for lock operations

Turn on **Require PIN for lock operations** (in the [PIN code section](#settings)) to reuse the same local alarm PIN as a gate on locking, unlocking, and opening. Once enabled, **every** `lock.lock` / `lock.unlock` / `lock.open` call has to carry the PIN, and one that carries the wrong PIN — or none at all — is rejected.

Worth enabling if you use [auto-disarm on unlock](#lock-automations): without it, unlocking the door from HA disarms the alarm without ever asking for the PIN that the alarm panel itself requires.

In the UI you're prompted for it: pressing lock, unlock, or open from the lock's more-info dialog, an Entities-card row, or a tile card's lock features pops up a code prompt. Home Assistant renders that prompt for locks as a plain text field rather than the numeric keypad you get on the alarm panel — locks publish their code format as a free-form regex, which the frontend uses only to validate what you type. Nothing this integration can change.

> [!WARNING]
> **This breaks anything that locks or unlocks without a PIN.** Only the Home Assistant UI prompts. Automations, scripts, REST/WebSocket callers, **and anything bridging your lock outwards — HomeKit, Alexa, Google Assistant, Assist** — get no prompt, so they start failing the moment you enable this option, with *"The code for `lock.front_door` doesn't match pattern `^\d+$`"*.
>
> Automations and scripts need the PIN passed explicitly:
>
> ```yaml
> action: lock.unlock
> target:
>   entity_id: lock.front_door
> data:
>   code: "1234"
> ```
>
> Bridges are configured separately — HomeKit Bridge, for instance, has its own per-entity `code` option that has to be set to the same PIN. Check everything that touches your locks before turning this on: silently losing voice or HomeKit control of a physical door is the sharpest edge of this feature.

Leave Home Assistant's own **Default code** setting on the lock entity (**Settings → Devices & services → Entities → _your lock_ → ⚙️**) **empty**. If it's filled in, HA substitutes it on every call and never prompts you — so if it matches your PIN the gate silently protects nothing, and if it doesn't match, **every lock and unlock fails with no way to enter the right PIN**. Clearing the field is the way back.

The integration's own [auto-lock-on-arm and auto-disarm-on-unlock](#lock-automations) automations are internal — they never prompt for or require a PIN.

### Lock automations

Each lock can be wired up under **Configure → Lock automation** with two optional behaviours:

![Autolocking configuration](./docs/images/autolocking.png)

- **Auto-lock on arm** — pick which circuits should lock the door when they arm. Tick **Interior** and arming Interior anywhere — main panel, Interior sub-panel, the Verisure app, the physical panel — locks the door.
- **Auto-disarm on unlock** — pick which circuits should be disarmed when the lock is unlocked from HA. The disarm and the unlock dispatch in parallel, so both finish in roughly the time of one, and your sub-panels animate the disarm in the meantime.

Auto-disarm only fires when the unlock comes from inside HA. Unlocking from the Verisure app or the physical lock doesn't disarm anything.

> [!IMPORTANT]
> **Disable autolock in the Verisure app before using auto-lock here.** Verisure's own autolock runs on its own timer and will fight this integration's arm-driven locking — leaving you with the door locking and unlocking unexpectedly. Turn it off in the app so this integration is the only thing driving the lock.

> [!NOTE]
> **The direction is reversed from the Verisure app.** The app unlocks when you disarm; this integration disarms when you unlock from HA. The usual reason to disarm is that you're about to open the door, so triggering off the unlock makes more sense than the other way around — and we only react to HA-initiated unlocks so the disarm and unlock stay in lockstep instead of drifting apart while we wait for a status poll.

When something goes wrong, you get a persistent notification:

| Notification | When it fires |
| ------------ | ------------- |
| **Auto-lock failed** | The auto-lock fired but the lock couldn't reach the locked state. |
| **Auto-disarm failed** | The pre-unlock disarm didn't disarm the configured circuits. The unlock still proceeds. |
| **Unlock failed** | The disarm succeeded but the lock didn't unlock — the alarm is now disarmed but the door is still locked. |

## Cameras

Each Verisure camera produces two entities — `camera.<name>` for the thumbnail and `camera.<name>_full_image` for the full-resolution image, which shows the thumbnail until the full-resolution image of the latest photo arrives. To request a fresh image, call the **`verisure_owa.capture_image`** service on a camera entity from an automation, the Developer Tools, or the bundled camera card's refresh button. You can also target an area, device, floor or label: each camera takes one picture, even though the target reaches both of its entities. To leave a camera out, exclude both of its entities. The thumbnail entity exposes a `capturing` attribute (true while a request is in flight) so dashboards and automations can react to it.

Captures can take up to 30 seconds to appear, depending on how busy the API is — the integration waits for a frame strictly newer than the one being displayed before completing.

### Custom Camera Card

There's a custom camera card (`verisure-owa-camera-card`) tailored to the Verisure camera entities.

![Camera Card](./docs/images/camera-card.png)

It shows the latest thumbnail image with:

- **Capture button** — shown in the top-right corner, requests a new photograph
- **Timestamp overlay** — displays when the image was taken, with a relative time and an absolute tooltip
- **Click to open** — clicking the image opens the HA more-info dialog. If a full-resolution image is available (auto-discovered from the same device), it opens the full-resolution entity; otherwise the thumbnail entity.

To add it to your dashboard, click **Add Card → Search for "Verisure OWA Camera Card"** and pick your camera entity from the dropdown. Only two options: `entity` (the thumbnail camera, required) and `name` (display name, optional — defaults to the device name).

```yaml
type: custom:verisure-owa-camera-card
entity: camera.sala
name: Sala
```

## Activity Log

The Activity Log mirrors the history shown in the Verisure app: arm/disarm events, who did them, intrusions, image requests, power cuts, and more.

![Activity Log](docs/images/activity-log.png)

The integration surfaces this history in four places:

- **An event entity** — `event.<alias>_activity` shows each new entry in the built-in **Logbook** and more-info, with the event's [category](#activity-log) as its `event_type` and the event's details in its attributes. Trigger automations on it directly — it's the Home Assistant-native way to consume the timeline, and needs no custom card.
- **A Lovelace card** — Add Card → "Verisure OWA Activity Log Card". Click any row for details (including images for image-request entries); the refresh button is top-right.
- **A sensor** — `sensor.<alias>_activity_log` exposes the most recent event as state, with the last 30 entries in its `events` attribute for templates and custom cards.
- **The event bus** — each new entry fires a `verisure_owa_activity` event you can trigger automations on.

### How often it refreshes

By default the integration **doesn't poll the activity log on a timer** — fetching it every minute is wasted effort for setups that never look at it. Refreshes happen on demand instead:

- The **card** pulls the latest entries while it's on screen — once on open, then once a minute. Close the dashboard and the polling stops.
- The **refresh button** (top-right of the card) and the **`verisure_owa.refresh_activity_log`** service fetch immediately.

There's a side effect on the **`event.<alias>_activity` entity and the `verisure_owa_activity` event bus** (both fire from the same new-event feed): with on-demand refresh, remote events don't fire (otherwise you'd get a burst of stale events the next time you open a dashboard — the sensor and card update silently instead). The exception is actions **you take from HA** — those fire as they happen, regardless of the polling setting. So with polling off, automations catch HA-originated activity but miss events from elsewhere (someone arming at the physical panel, an intrusion, a power cut).

If you want every event to fire on the bus, turn on continuous polling under **Settings → Integrations → Verisure OWA → Configure → Activity Log and Events**.

Each entry carries a **category** — a stable label for the type of event. The full list:

`armed`, `armed_with_exceptions`, `arming_failed`, `disarmed`, `alarm`, `alarm_resolved`, `tampering`, `sabotage`, `image_request`, `power_cut`, `power_restored`, `status_check`, `communication_failed`, `communication_restored`, `door_opened`, `door_closed`, `routine_executed`, `tag_or_remote_activated`, `high_temperature`, `unknown`.

### Activity events vs the alarm panel entity

For automations, you have two natural triggers to choose from. Use the **alarm panel entity** (`alarm_control_panel.<alias>`) when you only care about the current armed/disarmed state — "turn the lights off when armed", "notify me when triggered", that kind of thing. Reach for **activity events** when you need who did it, what zones were involved, or for events the panel state doesn't reflect at all (tampering, sabotage, image requests, power cuts).

If both would work, the panel entity is simpler.

### Triggering automations on activity events

Trigger on a category and you'll catch every event of that kind:

```yaml
trigger:
  - platform: event
    event_type: verisure_owa_activity
    event_data:
      category: disarmed
```

Useful fields on `trigger.event.data`:

| Field | What it tells you |
| ----- | ----------------- |
| `category` | The stable label above (always present). |
| `alias` | The panel's own description, in your panel's language. |
| `verisure_user` | The Verisure account name that performed the action, if any. |
| `injected` | `true` if this event came from a Home Assistant action (see below). |
| `unconfirmed` | `true` when an injected command was accepted by the panel but timed out before confirmation (e.g. an unconfirmed forced arm). |
| `auto_forced` | `true` when this injected `armed_with_exceptions` event was produced by server-side auto-force-arm. |

#### "Who disarmed it?" example

```yaml
trigger:
  - platform: event
    event_type: verisure_owa_activity
    event_data:
      category: disarmed
action:
  - service: notify.mobile_app
    data:
      message: "Alarm disarmed by {{ trigger.event.data.verisure_user or 'someone at the panel' }}"
```

#### Home Assistant actions, panel echoes, and the `injected` flag

When you arm, disarm, or request an image **from Home Assistant** (the card, an automation, the alarm panel entity, a service call), the integration writes an enriched event into the log immediately — tagged with the actual HA user, any arming exceptions, and the captured image where applicable. These entries show a small Home Assistant badge in the card, have `injected: true`, and fire on the `verisure_owa_activity` bus straight away.

The panel records that same action too and returns it on the next refresh, usually attributed to the Verisure account the integration signs in as. The integration pairs this **echo** to the HA event by category and timestamp (within a few seconds, so it works even hours later and regardless of how the panel names the user) and tags it `duplicate_of: "<injected id>"`. The echo is **kept** — its entry carries the panel's native-language description and precise `type`, which the generic injected row lacks — but the card folds it into the HA event's detail (unfold the row to see the "Verisure record") instead of showing a second row, and it does **not** fire on the event bus. So an HA-issued action enriches the log once and triggers automations once.

If you specifically want to react **only** to actions taken outside Home Assistant (at the panel, in the Verisure app, etc.), exclude the injected entries with a template condition:

```yaml
condition:
  - condition: template
    value_template: "{{ not trigger.event.data.injected }}"
```

### Help us improve coverage

Two things to keep an eye out for and [open an issue](https://github.com/guerrerotook/securitas-direct-new-api/issues) about:

- **Unknown event rows.** If a row shows up as "Unknown event", the panel sent a code we haven't catalogued. Click the row to expand it — there's a prompt asking for a screenshot. Send that along with a note about what triggered it (a manual disarm, an alarm test, etc.).
- **Missing HA enrichment.** If you arm, disarm, force-arm, or take an image from HA and the log shows a plain row (no HA badge, no user name) instead of an enriched one, we don't yet inject for that category. Tell us what you did and what showed up.

## Automations & Scripts

Arm and disarm using the standard `alarm_control_panel.alarm_arm_*` actions (`alarm_arm_home`, `alarm_arm_away`, `alarm_arm_night`, `alarm_arm_vacation`, `alarm_arm_custom_bypass`) and `alarm_control_panel.alarm_disarm`. Only the modes you've mapped in the [Alarm State Mappings](#alarm-state-mappings) will work — calling `alarm_arm_home` on a panel where Home is blank fails with an error. Pass `code: "12345"` if you have a PIN configured.

```yaml
action: alarm_control_panel.alarm_arm_away
target:
  entity_id: alarm_control_panel.my_alarm
data:
  code: "12345"
```

### Integration services

| Service | Target | Description |
|---|---|---|
| `verisure_owa.refresh_alarm` | `alarm_control_panel.*` | Authoritative status round-trip with the panel (not a lightweight read). Same as the alarm card's refresh button. |
| `verisure_owa.capture_image` | `camera.*` | Request a fresh image capture. Takes one picture per camera, even when the target reaches both its thumbnail and full image entities. To leave a camera out, exclude both of its entities. Waits up to 30 s for a strictly newer frame before completing. Injects an `image_request` activity event. |
| `verisure_owa.refresh_activity_log` | `sensor.*_activity_log` | Foreground-refresh the activity timeline on demand. Same as the activity log card's refresh button. (Background polling is off by default — see [Activity Log → How often it refreshes](#how-often-it-refreshes).) |
| `verisure_owa.fetch_activity_image` | `sensor.*_activity_log` | On-demand historical image fetch for an activity event. Returns base64-encoded bytes + `mime_type` (response service). Takes required `id_signal` + `signal_type` fields. |
| `verisure_owa.force_arm` | `alarm_control_panel.*` | Force-arm overriding non-blocking exceptions from a previous failed arm. See [Force Arming](#force-arming-advanced). |
| `verisure_owa.force_arm_cancel` | `alarm_control_panel.*` | Cancel a pending force-arm context and dismiss the arming-exception notification. |
| `verisure_owa.set_auto_force_arm` | `alarm_control_panel.*` | Turn server-side auto-force-arm on or off (`enabled: true/false`) for this installation without reloading. |

`force_arm` and `force_arm_cancel` also work as `securitas.*` aliases (kept indefinitely for v4-era automations). All other services are `verisure_owa.*` only. The pre-v5.0.2 `button.*_capture` and per-installation refresh button still work but are deprecated — call the services above instead.

## Force Arming (advanced)

Most users won't need anything below — Home Assistant's native More Info dialog and Tile card, and the built-in mobile notifications, already handle the "window left open" case. This section is for people writing their own automations against the `verisure_owa_arming_exception` event, or calling `verisure_owa.force_arm` directly.

### What happens when arming is blocked

The arm stops. The entity shows the state before the arm or, if an exception blocked a two-step arm at its second command, what the first command left (part of the alarm armed, or Disarmed when that first command was a disarm). It also gains `arm_exception_active`, `force_arm_available`, `arm_exceptions` (zone names matching `arm_exception_details`), and `arm_exception_details` (grouped `{alias, device_type, statuses}` entries) attributes, and a `verisure_owa_arming_exception` event fires (always, regardless of the notifications toggle). The native More Info dialog, the Tile card, the deprecated custom card, and notifications list the affected sensors and—when non-open warnings such as low battery or supervision occur—their localized reason labels. **Force Arm** is offered only when the panel explicitly permits it; on panels that prohibit forcing (observed in Spain), the warning instead tells you to resolve the issue and retry.

When force-arming is allowed, you then have ~180 seconds to either fix the underlying issue and arm normally, or force-arm from the native More Info dialog, the Tile card, the deprecated custom card, the mobile notification, the `verisure_owa.force_arm` service, or your own automation. After that the context expires and you have to retry.

Some panels refuse force-arming altogether (Spain has been observed). The sensor names are still shown, but there is no **Force Arm** action — close those zones and retry.

### Auto-force-arm tick box

If reacting to the "window left open" or low-battery prompt every time is a chore, you can have Home Assistant retry with force automatically on the server. Turn on **"Offer an auto-force-arm tick box in the alarm controls"** in the [settings](#settings) (off by default — force-arming bypasses open doors/windows, low battery, and supervision warnings, and some panels don't support it at all). The alarm's More Info dialog, a [Tile card](#tile-card) with **Alarm modes** and the **Verisure OWA Open Sensors** feature, and the deprecated alarm card then show an **Automatically force-arm past sensor exceptions** tick box next to the arm buttons. Home Assistant's Alarm panel card can't show it; use its More Info dialog.

The tick box controls a server-side setting (`auto_force_arm_active`, persisted per installation without reloading and also toggleable via `verisure_owa.set_auto_force_arm`), so ticking it on one screen enables it across all screens, voice assistants, and automations. When it is turned on, any arm that hits a forceable exception — whether open sensor, low battery, or supervision — retries once with force automatically inside the integration instead of waiting for confirmation. On success, the bypassed sensors and their reasons are recorded in the [activity log](#activity-log) as "Armed with exceptions" and a confirmation notification lists every bypassed sensor (when built-in notifications are enabled). When the panel prohibits forcing (`allowForcing: false`), the integration never retries and sends the normal warning instead. With the tick box turned off, one-off forcing works as usual via the Force Arm prompt, the mobile notification action, or `verisure_owa.force_arm`.

### The `verisure_owa_arming_exception` event

| Field | What it tells you |
| ----- | ----------------- |
| `entity_id` | The alarm panel entity that failed to arm. |
| `mode` | The HA state that was attempted (`armed_away`, `armed_home`, …). |
| `zones` | Open zone names, e.g. `["Kitchen window", "Bedroom sensor"]`. |
| `allow_forcing` | Whether this panel permits force-arming past the listed sensors (`false` when `auto_forced` is `true`, since the integration already forced the arm). |
| `auto_forced` | `true` when server-side auto-force-arm already retried and forced this arm automatically; omitted otherwise. No force-arm context is stored when `auto_forced` is `true`, so calling `verisure_owa.force_arm` is a no-op. |
| `unconfirmed` | `true` when an auto-forced retry was accepted by the panel but timed out before confirmation; omitted otherwise. |
| `details.installation` | The Verisure installation number. |
| `details.exceptions` | Full exception list from the API (`status`, `deviceType`, `alias`, where `status` is `"0"` open, `"2"` low battery, `"4"` supervision). |

### The `verisure_owa_force_arm_expired` event

Fires when the 180 s force-arm window expires without the user acting on it. Useful for sending a follow-up message ("alarm was not armed — please retry") that's distinct from the initial "arming blocked" alert. Fires regardless of the notifications toggle.

| Field | What it tells you |
| ----- | ----------------- |
| `entity_id` | The alarm panel entity whose force-arm context expired. |
| `mode` | The HA state that was originally attempted. |
| `zones` | Open zone names from the original failure. |
| `details.installation` | The Verisure installation number. |
| `details.exceptions` | Full exception list captured at the original failure. |
| `_event_id` | UUID for deduplication. |

### The `verisure_owa_arming_exception_dismissed` event

Fires when an active force-arm context is cleared by something other than the user tapping **Force Arm** or **Cancel** — either a different arm/disarm action ("user moved on"), or the integration itself being torn down (options change, reauth, reload) while the context was still alive. Does NOT fire from the canonical resolutions (`async_force_arm` / `async_force_arm_cancel`). Useful for dismissing your own custom notifications when the context goes away involuntarily.

| Field | What it tells you |
| ----- | ----------------- |
| `entity_id` | The alarm panel entity that HELD the dismissed context (may differ from the panel the user just interacted with — multi-panel installations are scoped per installation). |
| `reason` | `"user_arm"`, `"user_disarm"`, or `"integration_reload"`. |
| `new_mode` | The state the user is moving to (`armed_home`, `armed_away`, …, or `"disarmed"`). `null` when `reason == "integration_reload"` — no new mode applies. |
| `details.installation` | The Verisure installation number. |
| `_event_id` | UUID for deduplication. |

**Watch out:** automations that match `reason in ['user_arm', 'user_disarm']` will miss the reload case. If you want the broader "context lost" signal, match on the event type alone or include `'integration_reload'`. Automations that read `new_mode.startswith(...)` will fail with an `UndefinedError` on the reload case — guard with `new_mode is not none` first.

### Writing your own automations

Disable **Built-in force-arm notifications** in the integration options, then trigger on the event. The most common pattern is to auto-force-arm only when the user picks Away (because at that point they've left the building):

```yaml
- alias: "Alarm: auto force-arm when leaving"
  triggers:
    - trigger: event
      event_type: verisure_owa_arming_exception
  conditions:
    - condition: template
      value_template: >-
        {{ trigger.event.data.mode == 'armed_away'
           and trigger.event.data.allow_forcing
           and not trigger.event.data.get('auto_forced', false) }}
  actions:
    - action: verisure_owa.force_arm
      target:
        entity_id: "{{ trigger.event.data.entity_id }}"
```

The `zones` field on the event makes it easy to send a custom notification with the open zone names, or to branch by mode (force-arm Away, only notify on Night, etc.). If you also use server-side auto-force-arm, check `trigger.event.data.get('auto_forced', false)` to distinguish an arm that was already forced automatically from one that is still waiting for confirmation.

### Notifying multiple people

The **Notify service** field accepts a single service name. To notify several people, create a notify group in `configuration.yaml`:

```yaml
notify:
  - platform: group
    name: Mobiles
    services:
      - service: mobile_app_your_phone
      - service: mobile_app_partner_phone
```

After a restart, `notify.mobiles` shows up in the dropdown. The action buttons in the notification are scoped to the installation, so any household member who taps **Force Arm** or **Cancel** triggers the right action.

**Don't include `notify.persistent_notification` in the notify group.** The integration already creates its own persistent notification directly. Adding `notify.persistent_notification` to your group will produce a second, duplicate persistent card every time arming is blocked — with no action buttons and a generic body. The integration filters `notify.persistent_notification` out of the **Notify service** dropdown for the same reason; if you build the group in YAML, leave it out yourself.

## Troubleshooting

- **HTTP 403 errors / rate limiting** — Verisure uses a web application firewall (WAF) that blocks requests if you poll too frequently. The integration retries ordinary requests once automatically. Sign-in and token-refresh requests are never re-sent to a server that answered, so a 403 on those surfaces straight away. If you see repeated 403 errors in the logs:
  - **Increase the update interval** — Go to **Settings → Integrations → Verisure OWA → Configure**, expand the **Advanced** section, and increase the **Update scan interval** (default: 120 seconds). Try 180 or 300 seconds.
  - **Increase the API request delay** — The **Delay between API requests** (default: 2 seconds) controls the minimum gap between consecutive API calls. Increasing this to 4–5 seconds reduces request bursts.
  - If you have **multiple installations** on one account, each one polls independently, multiplying the request rate. All API requests to the same country domain are serialized through a shared queue, which helps, but the total volume still increases with each installation.
- **Alarm shows wrong state after using the Verisure app** — Periodic polling reads the last known status from the Verisure server, which may take a moment to reflect changes made via the app. Press the **Refresh** button to force an immediate panel check.
- **Arm/disarm logs `not confirmed within timeout`** — On a slow or congested backend the panel can accept an arm/disarm but not confirm it within the poll window. The integration shows the **intended** state provisionally (with a "… not confirmed" notification) and reconciles automatically on the next status read — it no longer reverts to the previous state or reports a hard failure. If this happens often, raise the **Operation poll timeout** under **Configure → Advanced**.
- **Stale lock state after lock/unlock** — If the lock shows the old state after a lock or unlock command and only self-corrects after the next periodic poll (~2 minutes), please [open an issue](https://github.com/guerrerotook/securitas-direct-new-api/issues) with your debug logs. We are actively improving lock status polling and your logs will help.
- **Cannot clear PIN code** — In the options flow, clear the PIN field and save. The PIN will be removed.
- **Devices unavailable, but you were never asked to sign in again** — When Verisure rejects your saved sign-in outright, the integration asks you to sign in again, or, if you keep your password, signs in with it first. When Verisure only refuses to renew it, with any error about the renewal itself, the integration keeps trying, and after 15 minutes a notice in **Settings → Repairs** says so. If instead no request to Verisure has worked for an hour, the notice says Home Assistant can't reach Verisure; signing in again won't help with that one. For a refusal you don't have to wait: go to **Settings → Devices & services → Verisure OWA**, open the three-dot menu on the entry, choose **Reconfigure**, and enter your Verisure password. The integration saves a fresh sign-in and reloads; your entities and settings stay as they are. To have the integration do this by itself, see [Keeping your password](#keeping-your-password) and its cost. More in [How signing in works](#how-signing-in-works).
- **2FA issues** — If 2FA fails, sign in again with **Reconfigure** from the entry's three-dot menu; if Verisure asks for a code, you'll get a new SMS. If that doesn't help, remove and re-add the integration. If that doesn't work either, create a new user in the Verisure mobile app, then log in to the customer web portal for your country to accept the terms of use before using those credentials in HA.
- **Switching from IPv4 to IPv6** — The address family is chosen once, when the integration signs in. If Home Assistant switches from IPv4 to IPv6 afterwards, restart Home Assistant so Verisure reconnects.

## Reporting Issues

If you encounter a bug or unexpected behavior, please [open an issue](https://github.com/guerrerotook/securitas-direct-new-api/issues) and include the following:

1. **Home Assistant version** and **integration version** (from Settings → Integrations → Verisure OWA).
2. **Country code** you are using.
3. **Debug logs** — enable debug logging from the UI: go to **Settings → Integrations → Verisure OWA**, click the three-dot menu, and select **Enable debug logging**. Reproduce the issue, then click **Disable debug logging** to download the log file.

   If you need debug logs **before the integration has been set up** (e.g. during initial installation), run this action from **Settings → Developer Tools → Actions**:

   ```yaml
   action: logger.set_level
   data:
     custom_components.securitas: debug
   ```

   Then retrieve the logs from **Settings → System → Logs → three dots in the top right corner → Show full logs**.
4. **Steps to reproduce** — what you did, what you expected, and what happened instead.
5. If the issue is about an **unmapped alarm state**, include the `protomResponse` code shown in the Verisure OWA integration log messages (after enabling debug logging and reproducing the issue). For a state code the integration doesn't recognise at all, the notice in **Settings → Repairs** names the code, so debug logging isn't needed.

### HAR file (for tricky bugs)

For protocol-level bugs — wrong alarm state, lock or camera misbehaving — a HAR capture of the requests the Verisure website makes is often the fastest way to a fix. Log in to your country's [Verisure customer site](https://customers.securitasdirect.es/owa-static/login), open the browser's **Developer Tools → Network** tab with **Preserve log** ticked and **graphql** in the filter, perform the action that's broken, then save the network log as HAR.

![Network tab](./docs/images/developer_console.png)
![Download HAR file](./docs/images/download_har.png)

> **Warning:** HAR files can contain credentials or session tokens. Either redact them (it's plain JSON) or email it to one of the maintainers directly.

The same technique is used to [capture payloads for new operations](./docs/new_operations.md) if you'd like to help add support.
