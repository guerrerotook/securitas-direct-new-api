# Changelog

Most recent at the top.  For changes prior to v5, see [the GitHub release notes](https://github.com/guerrerotook/securitas-direct-new-api/releases).

## v5.13.0

### Added

- **Read-only mode** ([#677](https://github.com/guerrerotook/securitas-direct-new-api/issues/677)): a new option, **Read-only mode**, lets Home Assistant follow your alarm without being able to act on it. With it on, the entry never arms, disarms, locks, unlocks or takes pictures for its installation, whatever asks it to, from dashboards, automations, scripts or voice assistants: the alarm panels offer no arm modes, so Home Assistant refuses to arm them, and disarming, locking, unlocking and taking pictures fail with a *read-only mode* error. The alarm state, the activity log and the `verisure_owa_activity` events keep working, so arming and disarming can still trigger your automations. It is off by default, so nothing changes unless you turn it on. See [Read-only mode](README.md#read-only-mode). Suggested and contributed by [@biko8](https://github.com/biko8) ([#679](https://github.com/guerrerotook/securitas-direct-new-api/pull/679)).

### Changed

- **Auto-force-arm now runs on the server and covers all forceable sensor exceptions**: when the auto-force-arm option is enabled in settings, the tick box in More Info, the Tile card, and the deprecated alarm card now controls a persisted server-side state (`auto_force_arm_active`, also controllable via `verisure_owa.set_auto_force_arm`) synced across every screen, voice assistant, and automation. Blocked arms retry once automatically past open sensors, low battery, and supervision warnings, and send a confirmation notification listing every bypassed device and reason. The browser-side arm tracker and `suppress_arm_exception_prompt` service have been removed. If you had already ticked the auto-force-arm box before upgrading, you will need to tick it again — the previous per-browser setting isn't carried over.

### Fixed

- **Non-open arming exceptions were mislabelled as open sensors and duplicated** ([#670](https://github.com/guerrerotook/securitas-direct-new-api/issues/670)): devices reporting low battery (`status: "2"`) or supervision (`status: "4"`) — such as QR photodetectors reporting both together — are now grouped once per device with their localized reason labels in notifications and the alarm controls, instead of showing duplicate names and asking you to "close" them. Activity log event type `5801` (*Error conectando principal total*) and exception status `"4"` (`supervision`) are also mapped. Reported and fixed by [@andreuSignes](https://github.com/andreuSignes) ([#671](https://github.com/guerrerotook/securitas-direct-new-api/pull/671)).
- **Warnings about Verisure OWA in the Home Assistant log on Home Assistant 2026.12** ([#668](https://github.com/guerrerotook/securitas-direct-new-api/pull/668)): Home Assistant 2026.12 warns about the old way integrations describe their devices, and about a value Verisure OWA used when you sign in again. Verisure OWA used the old ways, so Home Assistant logged warnings asking you to report it to the integration's author, and they would have stopped working in Home Assistant 2027.12. It now uses the new ways, and works the same on older versions.

## v5.12.0

### Fixed

- **The full image camera showed a placeholder picture instead of the latest photo** ([#662](https://github.com/guerrerotook/securitas-direct-new-api/issues/662)): after a restart or reload, a `*_full_image` camera showed the placeholder if the latest photo was over an hour old, and also if a single download of the full image failed. Home Assistant now fetches the full image at the next refresh, tries up to three times for each photo, and shows the thumbnail until the full image arrives. The thumbnail also replaces an older full image, so the two cameras no longer show different photos. Thanks to [@pocharlies](https://github.com/pocharlies) for the report.

## v5.11.0

### Added

- **Install from the Home Assistant Marketplace** ([#659](https://github.com/guerrerotook/securitas-direct-new-api/pull/659)): from Home Assistant 2026.11, the Marketplace replaces HACS. Go to **Settings > Marketplace** and search for Verisure OWA. If you installed with HACS, you don't need to do anything: the Marketplace takes over when you update Home Assistant, and Verisure OWA keeps getting updates. HACS is still the way to install on Home Assistant 2026.10 or older.

### Fixed

- **The card editors lost their text fields on Home Assistant 2026.11** ([#659](https://github.com/guerrerotook/securitas-direct-new-api/pull/659)): the name field of the alarm and camera card editors, and the perform-action fields of the alarm card editor, did not appear. They are back, and work the same on older versions.
- **The force-arm tick box lost its label on Home Assistant 2026.11** ([#659](https://github.com/guerrerotook/securitas-direct-new-api/pull/659)): the auto-force-arm tick box in More Info and on the Tile showed no text. It now shows its label on every version, and clicking the label ticks the box.
- **Alarm panels showed the installation name twice** ([#659](https://github.com/guerrerotook/securitas-direct-new-api/pull/659)): a panel appeared as `Home Main - Home`. Panels are now called `Home Main`, `Home Interior`, `Home Perimeter` and `Home Annex`. Your entity IDs do not change, and neither does a name you set yourself. The alarm card shows the new name too, unless you gave the card its own.
- **Some Verisure OWA actions failed unless you picked individual entities** ([#661](https://github.com/guerrerotook/securitas-direct-new-api/pull/661)): **Refresh alarm**, **Capture image**, **Refresh activity log** and **Fetch activity image** failed with an error when you targeted an area, device, floor or label, or used an `exclude` block on Home Assistant 2026.11. They now work with all of these, and an excluded entity is left out. **Capture image** takes one picture per camera, even when the target reaches both the thumbnail and full image entities of that camera. To leave a camera out of **Capture image**, exclude both of its entities.

## v5.10.0

### Added

- **Optional tick box to keep your password, so the integration can sign in again by itself** ([#652](https://github.com/guerrerotook/securitas-direct-new-api/issues/652)): the setup, sign-in-again and **Reconfigure** screens have a **Keep my password** tick box, off by default. With it ticked, when Verisure refuses the saved sign-in the integration signs in with your password straight away, also after a restart, instead of waiting for you. The cost is that your password is stored unencrypted in Home Assistant's configuration files and backups, where anyone who can read them can read it. If Verisure rejects the kept password, the integration stops using it, removes it and asks you to sign in again; the password you type then is kept. To turn it off, untick it in **Reconfigure**, or in the **Sign-in** section of the entry's **Configure** screen, which works even while Verisure can't be reached; the stored password is deleted at once. See [Keeping your password](https://github.com/guerrerotook/securitas-direct-new-api#keeping-your-password). Thanks to [@dfischer0](https://github.com/dfischer0) for the report and the log.
- **A notice when Home Assistant can't reach Verisure** ([#652](https://github.com/guerrerotook/securitas-direct-new-api/issues/652)): when no request to Verisure has worked for an hour, a notice in **Settings → Repairs** says so and suggests checking that the Verisure app works and that Home Assistant is online. It clears itself as soon as a request works, and doesn't show while a notice about signing in already explains the problem. See [How signing in works](https://github.com/guerrerotook/securitas-direct-new-api#how-signing-in-works).

### Changed

- **Any error Verisure sends back about renewing the saved sign-in now counts as a refusal** ([#652](https://github.com/guerrerotook/securitas-direct-new-api/issues/652)): until now only a few known errors did, so a new one left your devices unavailable with no notice, retried in silence. Now any such error counts, apart from Verisure's own timeouts and server errors, which are still treated as ordinary outages. After 15 minutes of refusals the notice in **Settings → Repairs** tells you, and explains how to sign in again with **Reconfigure**. Thanks to [@dfischer0](https://github.com/dfischer0) for the report and the log.

### Fixed

- **Signing in with your password during a fault at Verisure's end was taken for a wrong password** ([#652](https://github.com/guerrerotook/securitas-direct-new-api/issues/652)): when Verisure times out or has a server error while the integration signs in with your password, the integration now treats it as a passing problem and tries again, instead of saying your password is wrong and asking you to sign in again. The setup dialog says it can't connect rather than "invalid credentials".
- **No notice when Verisure kept refusing the saved sign-in with "Il y a eu une erreur. Veuillez réessayer ultérieurement."** ([#652](https://github.com/guerrerotook/securitas-direct-new-api/issues/652)): Verisure can refuse to renew the saved sign-in with an error that says "try again later" and keep doing so for hours, while its own apps still work. The integration took this for a short outage, so it retried in silence and your devices stayed unavailable until you signed in again yourself. It is now handled like the other refusals fixed in 5.9.3: after 15 minutes a notice in **Settings → Repairs** tells you, and explains how to sign in again from the entry's **⋮** menu with **Reconfigure**. The notice clears itself once Verisure accepts the sign-in again. Thanks to [@dfischer0](https://github.com/dfischer0) for the report and the log.

## v5.9.3

### Fixed

- **The integration asked for your password when Verisure refused the saved sign-in for a couple of minutes** ([#647](https://github.com/guerrerotook/securitas-direct-new-api/issues/647)): when Verisure refused to renew the saved sign-in a few times in about two minutes, the integration gave up, asked you to enter your password again, and stayed unavailable until you did — even though such a refusal is often a temporary problem at Verisure. It now keeps trying, every few minutes once the refusals have lasted 15 minutes. At that point a notice in **Settings → Repairs** says so and explains how to sign in again yourself if it doesn't recover: open the entry's **⋮** menu and choose **Reconfigure**. The notice clears itself once Verisure accepts the sign-in again. If Verisure rejects the sign-in outright, you are still asked for your password at once. Thanks to [@mglmor-pt](https://github.com/mglmor-pt) for the report and the log.

## v5.9.2

### Fixed

- **With two or more installations on one Verisure account, changed options were ignored** ([#643](https://github.com/guerrerotook/securitas-direct-new-api/issues/643)): the alarm panels and locks of every installation used the options of the installation that signed in first, as they were when Home Assistant started — its button mappings, PIN, notification settings and timeouts. So **Away** mapped to **Total + Perimeter** could still arm the interior only, even after reloading. Each installation now uses its own options, and a change applies when you save it. The one exception is **Delay between API requests**: it paces requests the installations share, so the value in use is the one the first installation to start had at the time; to change it, set the same value on every installation and restart Home Assistant. A photo taken on a camera of such an installation also shows at once instead of at the next refresh. Thanks to [@cenacolocortinovis](https://github.com/cenacolocortinovis) for the report and the debug log.

## v5.9.1

### Fixed

- **Old activity entries were re-sent as new `verisure_owa_activity` events, in bursts** ([#639](https://github.com/guerrerotook/securitas-direct-new-api/issues/639)): with activity polling on, once the activity log held more than 30 entries, a poll that came back short made hidden older entries fire again, so automations re-ran for arm failures from weeks before. An entry now fires only the first time it is seen. Thanks to [@rpouetpouet](https://github.com/rpouetpouet) for the report and the diagnosis.

## v5.9.0

### Added

- **Auto-force-arm tick box on the Tile card** ([#622](https://github.com/guerrerotook/securitas-direct-new-api/pull/622)): shown on a Tile with **Alarm modes** and the **Verisure OWA Open Sensors** feature when the setting is on. See [Auto-force-arm tick box](https://github.com/guerrerotook/securitas-direct-new-api#auto-force-arm-tick-box).
- **Reconfigure** ([#630](https://github.com/guerrerotook/securitas-direct-new-api/pull/630)): the entry's three-dot menu can now sign you in to Verisure again, without deleting and re-adding the integration.

### Changed

- **A refused login is explained in Settings → Repairs** ([#631](https://github.com/guerrerotook/securitas-direct-new-api/pull/631)) instead of a notification quoting Verisure's error. A blocked account is told to use "Forgot password" first.
- **The tick box only force-arms arms started from its own buttons** ([#622](https://github.com/guerrerotook/securitas-direct-new-api/pull/622)), not ones from an automation or the Verisure app.
- **Repairs notice for an alarm state the integration doesn't recognise** ([#623](https://github.com/guerrerotook/securitas-direct-new-api/pull/623)), such as code N. Disarming still works meanwhile.
- **Repairs notice for an installation added twice on one account** ([#623](https://github.com/guerrerotook/securitas-direct-new-api/pull/623)). Until you remove one, only the entry that starts first runs its alarm panels; afterwards, reload the one you kept if its entities are missing.

### Fixed

- **The alarm showed "unknown" for up to 20 seconds after a restart or an options change** ([#628](https://github.com/guerrerotook/securitas-direct-new-api/pull/628)): waiting requests to Verisure are now served in the order they arrived, with commands you start still going first.
- **The More Info dialog was empty until a dashboard had been opened** ([#624](https://github.com/guerrerotook/securitas-direct-new-api/issues/624)). The old **verisure-owa-more-info.js** dashboard resource is removed automatically. Thanks to [@andersonmkr-ux](https://github.com/andersonmkr-ux) for the report.
- **Disarm pressed while the alarm was arming was ignored** ([#623](https://github.com/guerrerotook/securitas-direct-new-api/pull/623)): it now waits for the arm, then disarms. The lock's "disarm when unlocked" does the same.
- **Alarm commands could clash** ([#623](https://github.com/guerrerotook/securitas-direct-new-api/pull/623)): commands from any of an installation's alarm panels, or from a lock, now wait for the one in progress instead of being ignored or sent together. Of several arm modes pressed on a busy panel, only the last runs.
- **Force Arm from the phone notification failed silently while the alarm was busy** ([#623](https://github.com/guerrerotook/securitas-direct-new-api/pull/623)): it now waits its turn, or a notification says why it couldn't.
- **Pressing an arm mode again after an unconfirmed arm sent nothing** ([#623](https://github.com/guerrerotook/securitas-direct-new-api/pull/623)): the integration now checks the alarm's real state and arms from there. A Refresh of that panel also settles it.
- **An arm blocked part-way by an open sensor showed the earlier state** ([#623](https://github.com/guerrerotook/securitas-direct-new-api/pull/623)): it now shows straight away what did arm.
- **A blocked arm went unnoticed if you closed More Info with auto-force-arm ticked** ([#622](https://github.com/guerrerotook/securitas-direct-new-api/pull/622)): with built-in notifications on, the "arm blocked" notification now follows about 15 seconds later.
- **The Force Arm controls are now in Catalan** ([#623](https://github.com/guerrerotook/securitas-direct-new-api/pull/623)).
- **Card names now match Home Assistant's pickers in each language** ([#623](https://github.com/guerrerotook/securitas-direct-new-api/pull/623)), for example **Mosaico** for the Tile card in Spanish and Italian.
- **A saved login Verisure stopped accepting was retried forever** ([#629](https://github.com/guerrerotook/securitas-direct-new-api/pull/629)): after a few refusals in a row, Home Assistant now asks you to sign in again.
- **Signing in again accepted any password while the old login still worked** ([#630](https://github.com/guerrerotook/securitas-direct-new-api/pull/630)): it now signs in with exactly the username and password you type.
- **A brief Verisure problem right after signing in again asked for your password at once** ([#623](https://github.com/guerrerotook/securitas-direct-new-api/pull/623)): it now gets the usual retry first.
- **Signing in again as an account that can't see the installation was accepted** ([#623](https://github.com/guerrerotook/securitas-direct-new-api/pull/623)): it is now refused. An email typed with different capitals counts as a different account.
- **Signing in again didn't take effect while another installation on the same account was running** ([#630](https://github.com/guerrerotook/securitas-direct-new-api/pull/630)): every installation on the account now moves to the new login.
- **A failed SMS request while signing in again switched to the new-setup form** ([#630](https://github.com/guerrerotook/securitas-direct-new-api/pull/630)): it now returns to the sign-in form.
- **Reopening a sign-in dialog closed at the phone or code step failed with "500 Internal Server Error"** ([#631](https://github.com/guerrerotook/securitas-direct-new-api/pull/631)): it now reopens at the password form.

## v5.8.0

The headline this release is that the integration now lives in Home Assistant's **native** UI: the standard alarm **More Info dialog** and the **Tile card** both surface open sensors and offer Force Arm, so arming past an open door or window no longer needs the custom card. Huge thanks to [@foxdalas](https://github.com/foxdalas) for contributing that work ([#586](https://github.com/guerrerotook/securitas-direct-new-api/pull/586)). As a result, the custom alarm card, badge and Mushroom chip are now deprecated. Alongside it, a new optional tick box arms past open sensors for you automatically, plus a handful of fixes — including one that stops the alarm getting stuck offline after a login problem.

### Added

**Force Arm across Home Assistant's native UI ([#586](https://github.com/guerrerotook/securitas-direct-new-api/pull/586)).**  When an open door or window blocks arming, the standard alarm **More Info dialog** and the **Tile card** now list the open sensors and offer Force Arm and Cancel right there — the familiar Home Assistant controls, with no custom card required. Panels that don't allow forcing (such as in Spain) still get the list and a note to close the sensors first. Contributed by [@foxdalas](https://github.com/foxdalas).

**Arm past open doors and windows automatically ([#566](https://github.com/guerrerotook/securitas-direct-new-api/issues/566)).**  A new tick box, off by default, arms straight past any open sensor instead of stopping to ask you to confirm each time. Your choice is remembered per device and works from both the alarm card and Home Assistant's native alarm More Info dialog (the Tile card does not offer it). Thanks to [@WSorban](https://github.com/WSorban) for the request.

**A clear heads-up for a rare restart problem ([#568](https://github.com/guerrerotook/securitas-direct-new-api/issues/568)).**  A few accounts still hit a server-side error on every restart that leaves the alarm unavailable until it is removed and set up again. This release adds optional detailed logging to help track down the cause, and now shows a single plain warning — with steps to help — the first time it happens, so affected users know what is going on instead of seeing an unexplained failure. Thanks to [@amullr](https://github.com/amullr) for the report.

**A native activity event entity ([#593](https://github.com/guerrerotook/securitas-direct-new-api/pull/593)).**  The panel's activity timeline — arms, disarms, intrusions, image requests, power events — is now also exposed as a Home Assistant `event` entity (`event.<alias>_activity`), so it appears in the built-in Logbook and can trigger automations directly, with no custom card. Each entry carries its category as the event type, translated in every supported language, and the newest event is always the one shown. The existing activity-log sensor, card and event bus are unchanged.

### Deprecated

**The custom alarm card, badge and Mushroom chip are deprecated ([#602](https://github.com/guerrerotook/securitas-direct-new-api/pull/602)).**  Home Assistant's own More Info dialog and Tile card now show open sensors and offer Force Arm, so these three will be removed in a future release. They keep working until then; the alarm card shows a notice, and the Home Assistant log names each dashboard that still uses one. See [how to switch](https://github.com/guerrerotook/securitas-direct-new-api#replacing-the-deprecated-alarm-card-badge-and-chip).

### Fixed

**XR cameras now appear in Home Assistant ([#616](https://github.com/guerrerotook/securitas-direct-new-api/issues/616)).**  XR cameras were skipped; they now get the same thumbnail, full-size image and capture button as other Verisure cameras, and appear by themselves after the update. Thanks to [@Alejandro0465](https://github.com/Alejandro0465) for the report and network capture.

**The alarm no longer goes unavailable with a DNS error ([#606](https://github.com/guerrerotook/securitas-direct-new-api/issues/606)).**  On some networks, looking up Verisure's server failed with `DNS server returned answer with no data`. The integration now looks it up over IPv4, and falls back to the normal lookup on IPv6-only networks. Thanks to [@Teuqol](https://github.com/Teuqol) for the diagnosis.

**A failed, deleted or abandoned setup no longer holds on to the shared sign-in ([#615](https://github.com/guerrerotook/securitas-direct-new-api/pull/615)).**  Installations on one account share a sign-in, and these cases kept it alive or took it from a working installation, causing extra sign-ins against Verisure's limit on how often one address may sign in.

**Removing, switching off or re-signing installations now tidies up fully ([#619](https://github.com/guerrerotook/securitas-direct-new-api/pull/619)).**  The dashboard cards and log filters are removed when the last installation goes, even in rarer cases, and signing an installation in again as a different account now releases the old account's sign-in.

**The alarm no longer gets stuck offline after a login problem ([#568](https://github.com/guerrerotook/securitas-direct-new-api/issues/568)).**  Some accounts — usually ones first set up before v5.7.0 — hit a repeating server error that left the alarm unavailable, and the only way out was to delete the integration and add it again. Now, when that keeps happening, Home Assistant simply asks you to sign in again: enter your password once and everything reconnects, including any other installations on the same account. A one-off error is still retried quietly, so a brief server hiccup won't send you to the sign-in screen. Thanks to [@amullr](https://github.com/amullr) and [@rencmbr](https://github.com/rencmbr) for the reports and logs.

**Sign-in requests are no longer retried when the server is busy.**  When the server replied "too many requests", the integration used to resend the same request. For sign-in and two-factor steps, resending could end the session instead of recovering it, so those are no longer retried; ordinary status checks still are.

**Blocked arming showed a confusing internal message.**  With a door or window open, some arm attempts showed a raw internal error instead of naming the open sensors. It now lists the sensors to close — on the card, in notifications and in the activity log.

**Force Arm was never offered on French systems ([#583](https://github.com/guerrerotook/securitas-direct-new-api/issues/583)).**  On French installations a blocked arm simply failed, with no way to force past the open sensors. It now lists them and offers Force Arm, just like everywhere else. Thanks to [@rpouetpouet](https://github.com/rpouetpouet) for the report and testing.

**A cleared alarm-mode setting came back by itself ([#575](https://github.com/guerrerotook/securitas-direct-new-api/pull/575)).**  Setting one of the alarm modes to "not used" didn't stick — it quietly reappeared the next time you opened the settings. Cleared modes now stay cleared.

**A tag or remote showed as "Unknown event" ([#579](https://github.com/guerrerotook/securitas-direct-new-api/issues/579)).**  Turning on an RFID tag or remote control from the Verisure app now appears as its own entry in the activity log instead of an unknown one. Thanks to [@philippemezzadri](https://github.com/philippemezzadri) for reporting it.

## v5.7.0

Two fixes: a partial-arming entry in the activity log that showed up as an unknown event now reads as an arm, and the refresh-login crash that left some accounts stuck on every restart is fixed at its root.

### Fixed

**Refresh-login crash on every restart left some accounts stuck ([#557](https://github.com/guerrerotook/securitas-direct-new-api/issues/557)).**  Some accounts — France especially — hit a server-side `xSRefreshLogin failed: Cannot read properties of undefined (reading 'fr')` error on every Home Assistant restart, and the integration stayed down in a retry loop until it was deleted and re-added.  The integration keeps its session alive by rotating the refresh token roughly every fifteen minutes and writing each new token back to the config entry, so the latest one survives a restart.  The catch: the session built during the initial login exists *before* its config entry does, and when Home Assistant then set up the new entry it reused that same session without ever attaching the entry to it — so every rotated token was dropped instead of saved.  On the next restart the integration reloaded the *original* token from disk, long since invalidated by all the rotations the server had performed, and the server rejected it.  The reused session is now attached to its config entry during setup, so rotated tokens are persisted and the newest valid token is the one restored after a restart.  If you run several installations on one account and remove the one the shared session happened to be saving through, persistence now hands off to a surviving installation instead of stranding it on a stale token, so the same failure cannot resurface there either.  Huge thanks to [@NatsuOnFire](https://github.com/NatsuOnFire), who reported it, captured the debug logs, tracked down the exact cause, and provided the fix — tested on their own French installation — and to [@benunter](https://github.com/benunter) for confirming it.

**A partial arm showed as "Unknown event" in the activity log ([#555](https://github.com/guerrerotook/securitas-direct-new-api/issues/555)).**  When the panel armed a partial mode it emitted event code `702`, which the integration did not recognise, so the activity log listed it as an *Unknown event* instead of an arm.  Code `702` is now mapped alongside the other arm signals, so a partial activation appears as an armed event — correctly grouped, iconed and coloured — like any other arm.  Thanks to [@philippemezzadri](https://github.com/philippemezzadri) for reporting it with the event details.

## v5.6.0

One fix, for anyone whose alarm has been reset remotely by Securitas' monitoring centre: disarming from Home Assistant no longer fails afterwards with an "unknown state" error.

### Fixed

**Disarm failed with "unknown state 'N'" after a central-station reset ([#551](https://github.com/guerrerotook/securitas-direct-new-api/pull/551)).**  When the monitoring centre cancels a false alarm and re-arms your system remotely, Verisure can leave the alarm in a state code this integration doesn't recognise (`N`).  Disarming from Home Assistant then failed outright: the alarm panel refused with *"Alarm is in unknown state 'N'"*, and unlocking a smart lock set to disarm-on-unlock silently skipped the disarm — opening the door over a still-armed alarm.  A disarm command is unconditional (it clears the alarm whatever state it is in), so disarming now goes ahead from any unrecognised state instead of refusing, while *arming* — which needs to know the current state to choose the right command — still declines and reports the code so it can be added.  Axis sub-panels disarm only their own circuit, and a smart-lock auto-disarm now clears every configured circuit when the state can't be read rather than skipping.  Thanks to [@danielmugica-beep](https://github.com/danielmugica-beep) for the detailed report.

## v5.5.0

The local alarm PIN can now guard your smart locks as well as the alarm panel — and it is stored hashed rather than in plain text.  Four fixes besides: a long-standing bug that silently discarded your PIN and alarm mappings shortly after a fresh install, an integration left permanently down by a network blip during Home Assistant startup, camera capture delivering nothing for long-idle cameras, and forward compatibility with Home Assistant 2026.8's device-registry change.

### Added

**Require the alarm PIN for smart lock operations ([#535](https://github.com/guerrerotook/securitas-direct-new-api/pull/535)).**  A new opt-in setting — **Require PIN for lock operations**, in the PIN section of the integration options — extends the local PIN you already use for disarming to locking, unlocking, and opening your smart locks.  There is no second PIN to manage: it reuses the one that is already there, and it is off by default and inert unless a PIN is set, so nothing changes until you turn it on.  It closes a real gap for anyone using [auto-disarm on unlock](https://github.com/guerrerotook/securitas-direct-new-api#lock-automations) — until now, unlocking the door from Home Assistant disarmed the alarm *without* ever asking for the PIN the alarm panel itself demands.  The integration's own auto-lock-on-arm and auto-disarm-on-unlock automations stay internal and are never gated.  Thanks to [@edwin-anne](https://github.com/edwin-anne) for the feature.

> [!WARNING]
> **Enabling this breaks anything that locks or unlocks without supplying the PIN.**  Only the Home Assistant UI prompts for it.  Your own automations and scripts need `code:` adding to their `lock.lock` / `lock.unlock` / `lock.open` calls, and anything bridging your locks outwards — HomeKit, Alexa, Google Assistant, Assist — has to be configured separately (HomeKit Bridge, for example, has its own per-entity `code` option).  Home Assistant's per-entity **Default code** setting must also be left empty, or it will either bypass the PIN or, if it is wrong, block every lock and unlock with no way to enter the right one.  See [Requiring a PIN for lock operations](https://github.com/guerrerotook/securitas-direct-new-api#requiring-a-pin-for-lock-operations) before turning it on.

### Fixed

**Camera capture delivered nothing for long-idle cameras ([#541](https://github.com/guerrerotook/securitas-direct-new-api/pull/541)).**  Requesting a fresh image for a camera left idle for days delivered nothing to Home Assistant until the next scheduled poll — up to 30 minutes later — even though the panel took the photo.  Verisure's CDN stops serving a thumbnail after some idle days, so the pre-capture baseline came back empty and `capture_image` returned that empty frame immediately instead of waiting for the freshly-taken one.  The freshness wait now engages even when the baseline is missing, polls through the empty responses until the real frame is published, and rides out a transient network blip mid-wait instead of dropping the whole capture.  Thanks to [@jpmreis](https://github.com/jpmreis) for spotting and fixing this on a live installation.

**Integration stayed down after a network blip during Home Assistant startup ([#540](https://github.com/guerrerotook/securitas-direct-new-api/pull/540)).**  A connect timeout escaped the transport unwrapped, so Home Assistant recorded a permanent setup failure it never retries and the integration stayed down until a manual reload.  Network-level failures are now raised as `APIConnectionError` and retried; connection resets and truncated response bodies, which escaped the same way, are covered too.  The distinct type also stops the poll loop misreading a dropped packet as a refusal: polling for confirmation of an arm, disarm or lock keeps retrying instead of aborting a command the panel already accepted.  And setup now applies the same genuine-versus-transient classification as [#528](https://github.com/guerrerotook/securitas-direct-new-api/pull/528) to a failed token refresh, so *any* transient failure there — a network blip, a 5xx, a 409 or a WAF block — retries instead of forcing re-authentication on a token-only account, closing the one refresh path #528 had not yet reached.

**A fresh install silently lost its PIN and alarm mappings minutes after setup ([#537](https://github.com/guerrerotook/securitas-direct-new-api/pull/537)).**  If you enabled any of the optional sub-panels (Interior, Perimeter, Annex) while first setting the integration up, your PIN, all five alarm-state mappings, the scan interval and the notify settings were quietly discarded on the first successful login — within minutes of finishing setup.  The visible symptoms were an alarm panel that had stopped asking for the PIN and accepted *any* code, and mapped buttons reverting to defaults.  Only installs that turned a sub-panel on during the initial wizard were affected; enabling one later, from the options dialog, was always safe.  The cause was that setup stores the sub-panel toggles separately from everything else, and the routine that keeps options and stored settings in step mistook that partial state for "the user has saved every setting", so it discarded the ones it could not see.  This bug predates the PIN work above — it is only now that its consequence was a disabled PIN rather than lost mappings.

If you were affected, the settings are gone and cannot be recovered: open the integration options once, re-enter your PIN and mappings, and save.  From then on this cannot recur on that installation.

**Forward compatibility with Home Assistant 2026.8's device-registry change ([#542](https://github.com/guerrerotook/securitas-direct-new-api/pull/542)).**  Home Assistant 2026.8 deprecates the `via_device` link this integration uses to nest each camera and smart lock under its alarm panel — removing it in 2027.8 — in favour of `via_device_id`.  The integration now feature-detects which one the running Home Assistant expects and uses it: `via_device_id` on 2026.8 and later, the original `via_device` on the cores it still supports back to 2025.2.  Child devices keep nesting under the panel exactly as before, with no deprecation warning on new Home Assistant and no break when the old link is removed.

### Security

**The alarm PIN is stored hashed instead of in plain text ([#536](https://github.com/guerrerotook/securitas-direct-new-api/pull/536)).**  The local PIN is never sent to Verisure — it only gates arm, disarm, and now lock actions inside Home Assistant — but it was written to the config entry verbatim, so a configuration backup, or a config dump attached to a support request, disclosed it directly.  It is now kept only as a salted PBKDF2-HMAC-SHA256 hash: a PIN you type can be checked against it, but the PIN itself can no longer be read back — not even by the integration.  Any existing PIN is hashed automatically on upgrade, with nothing for you to do.  The one visible consequence is that the options field can no longer be pre-filled with your real PIN, so it shows a fixed `●●●●●●●●` mask once one is set: leaving the mask untouched keeps the PIN, clearing the field removes it, and typing anything else replaces it.  A forgotten PIN can't be recovered — clear the field and set a new one.  See [How the PIN is stored](https://github.com/guerrerotook/securitas-direct-new-api#how-the-pin-is-stored).  Thanks to [@edwin-anne](https://github.com/edwin-anne) for the change.

## v5.4.1

Three fixes: the Home Assistant automation editor no longer breaks — for every integration, not just this one — whenever this integration is loaded; token-only accounts are no longer dragged to a re-authentication prompt by transient backend session errors; and the coordinator degrades gracefully instead of crashing when the comfort / air-quality API returns partial sensor data.

### Fixed

**Automation editor "Target could not be loaded" while the integration is loaded ([#525](https://github.com/guerrerotook/securitas-direct-new-api/pull/525)).**  On recent Home Assistant (reproduced on 2026.7.1), adding *any* action in the automation editor failed: the target picker showed "Target could not be loaded" and the websocket call returned `unknown_error` — for every device, not only this integration's entities.  The six services registered through `async_set_service_schema` declared their `target` entity filter as a bare mapping (`{"integration": …, "domain": …}`).  Unlike `services.yaml` — which Home Assistant validates and normalises with `cv.ensure_list` at every level — that registration path copies the target through unchanged, so the automation-editor lookup iterated the mapping's string keys and raised `AttributeError`.  Because Home Assistant builds that lookup once across *all* installed integrations, the single malformed entry aborted it for every device.  Both the entity filter and its `domain` are now declared as lists — the outer list stops the crash, and the inner list keeps the filter matching this integration's own entities — with a regression test guarding the shape.  Thanks to [@MarcelHoell](https://github.com/MarcelHoell) for the diagnosis and fix.

**Spurious daily/weekly re-authentication on token-only accounts during backend wobbles ([#528](https://github.com/guerrerotook/securitas-direct-new-api/pull/528)).**  Two Spain users were being forced to re-authenticate every day or two even though their refresh token was healthy the whole time — in the debug logs, 493 of 493 token refreshes returned `OK`.  The reauth was self-inflicted: a transient server-side 403 — *"Invalid session. Please, try again later."* — that outlived a *successful* token refresh was routed into `login()`, which for a refresh-token-only account (no stored password since v5.1.0) always fails with "no password available" and was misclassified as a genuine auth failure, raising a re-authentication prompt.  Session-expiry recovery now classifies on the actual server response instead: a 403 that survives the client's own refresh-and-retry is treated as a transient backend desync and simply retried on the next poll, while a genuinely dead refresh token (error `60067`) still prompts re-authentication as it should.  The same genuine-versus-transient distinction was extended to camera thumbnail fetches, and a faithful repro of the observed reauth sequence is now a regression test.

**Coordinator crash on partial comfort / air-quality data ([#528](https://github.com/guerrerotook/securitas-direct-new-api/pull/528)).**  During the same backend hiccups the comfort and air-quality API can return a null status object, null humidity or temperature readings, or a present-but-null `current` value.  `get_sentinel_data` and `get_air_quality_data` crashed on these — a `dict.get` default only fills in *absent* keys, not present-but-null ones — so the whole coordinator update failed.  Both now degrade gracefully to empty/zero instead of raising.

## v5.4.0

The always-visible alarm chip now appears almost instantly on a cold dashboard load, the activity log recognises smart-lock door and Verisure-routine events instead of labelling them "Unknown event", and the card UI is fully localised and screen-reader friendly.

### Performance

**The alarm chip and badge load fast on a cold start ([#518](https://github.com/guerrerotook/securitas-direct-new-api/pull/518)).**  The always-visible Verisure alarm chip used to live inside the 90 KB alarm-card bundle, so on a cold companion-app load the whole bundle had to download before the chip could register and render — it could take 5–10 seconds to appear, long enough that the alarm might trigger before you could tap to disarm.  The chip and badge are now split into their own lightweight module (a ~43 KB render path) that loads independently of the heavy card and editor, so the chip shows up almost immediately.  Card bundles are now also hard-cached for 31 days with version-stamped imports, so the browser and companion app serve them from cache on later cold opens instead of re-downloading them — with a CI guard that keeps every cache-bust token in sync with the release version.

### Added

**Smart-lock door and Verisure-routine events in the activity log ([#512](https://github.com/guerrerotook/securitas-direct-new-api/issues/512), [#513](https://github.com/guerrerotook/securitas-direct-new-api/issues/513), [#514](https://github.com/guerrerotook/securitas-direct-new-api/pull/514)).**  Three panel event types used to show up as "Unknown event": a connected smart lock opening a door and auto-locking it again a few minutes later, and a Verisure-app routine firing — the user-scheduled automations that can arm or disarm the alarm.  They are now recognised as distinct **Door opened**, **Door closed**, and **Routine executed** categories, each with its own icon, colour, and label in every supported language.

### Changed

**Full frontend localisation and accessibility pass ([#519](https://github.com/guerrerotook/securitas-direct-new-api/pull/519)).**  The strings that were still hardcoded in English across the alarm, camera, and activity-log cards — the PIN keypad's clear and delete buttons, the unavailable-state notice, the alarm-card editor labels, the camera capture button, and the activity-log editor labels — are now translated in every supported language.  The PIN keypad, camera capture, and popup close buttons also gained accessible names so screen readers can announce them, and a dialog connection-listener leak was fixed.  Automated CI guards now block any new untranslated string or hardcoded English UI label.

## v5.3.0

Arm and disarm no longer report a false failure — and roll the panel back to a stale, untrustworthy state — when the backend accepts the command but is slow to confirm it.

### Fixed

**Arm/disarm wrongly reported as failed when the backend is slow to confirm ([#508](https://github.com/guerrerotook/securitas-direct-new-api/issues/508)).**  On some backends — notably Italy (SDVECU) — the panel accepts an arm or disarm (the command returns `OK`) but the follow-up confirmation poll can sit on `processing.request` past the timeout.  The integration used to treat that timeout as an outright failure: it rolled the entity back to its previous state, logged an error, and raised an "arm/disarm failed" notification — even though the panel had actually carried out the command.  The result was a Home Assistant alarm state that couldn't be trusted (showing `disarmed` while the panel was armed, or the reverse) plus spurious failure alerts.  A command the backend has accepted but not yet confirmed is now treated as **accepted-but-provisional**: the entity optimistically shows the intended state, flags it as provisional, logs a *warning* rather than an error, and posts a distinct "not confirmed" notification — then reconciles automatically against the next authoritative status read.  Genuine failures still roll back and notify exactly as before.  A re-entry guard also stops a duplicate command being sent while one is already in flight.

### Added

**Configurable operation poll timeout.**  A new **Operation poll timeout** option (Configure → Advanced; default 120 s, range 60–300 s) sets how long to wait for the panel to confirm an arm/disarm before treating it as accepted-but-unconfirmed.  Raise it if you see "not confirmed within timeout" warnings in the log.

## v5.2.0

Re-authentication is now reserved for genuine credential problems, and transient Verisure backend hiccups no longer drag you to the login screen.

### Fixed

**Spurious re-auth prompts during backend wobbles ([#502](https://github.com/guerrerotook/securitas-direct-new-api/pull/502)).**  A short Verisure-side outage — an "Invalid session, try again later" (HTTP 403), a 500 on the zones endpoint, or even a server-side crash in the token-refresh call — used to surface as a Home Assistant re-authentication request, even though your username and password were perfectly fine.  The integration now classifies failures: only a genuine auth problem (wrong credentials, a blocked account, 2-factor required, or an explicitly revoked token) triggers a re-auth prompt.  Everything else — server errors, timeouts, WAF blocks, transient session drops — is treated as temporary and simply retried on the next poll, so the integration heals itself once Verisure recovers, with no clicking required.  The password is still never stored on disk; the fix does not reintroduce it.

### Added

**Visible, reportable diagnostics when recovery stalls.**  Because ambiguous failures are now retried indefinitely rather than forcing a re-auth, the logs make it obvious when something is genuinely stuck: after several consecutive transient auth-recovery failures the integration logs an escalating warning — stating that re-auth is being deliberately withheld, how long the trouble has lasted, the exact server response, and a link to file an issue — so a misclassified, truly-dead session can be spotted and reported instead of silently retrying forever.

## v5.1.2

A bugfix release for Spain (and any market) hitting repeated re-authentication failures since v5.1.0.

### Fixed

**Session drops every few hours ([#499](https://github.com/guerrerotook/securitas-direct-new-api/issues/499)).**  Since v5.1.0 the password is used once to mint a long-lived refresh token and then dropped from storage.  Two problems combined to break that on Spanish accounts: when the short-lived session token expired, the several entity coordinators that share one connection would all try to refresh at the same instant, racing each other over the single-use refresh token — the first won, the rest were rejected.  A rejected refresh then fell back to a password login, but the password was already gone, so the integration sent an empty one and the server replied "el usuario o la contraseña son incorrectos" — which also counts toward the three-strikes account lock.  Token renewal is now serialized so only one refresh runs at a time, and a refresh failure with no stored password now triggers a clean re-auth prompt instead of an empty-password login.

## v5.1.1

Bugfix release.

**Disarm fallback restored.**  Some panels — observed on Spanish installations in night+perimeter mode — reject the combined `DARM1DARMPERI` disarm command with an HTTP 404 ("Requested data not found") instead of the more usual 400.  Pre-v5 code fell back to plain `DARM1` on any non-busy error, but the v5 resolver/executor only fell back on 400, so on these panels the disarm appeared to silently fail.  The executor now treats 404 the same as 400 — a permanent panel-side rejection of *this* specific command — and falls through to `DARM1`, restoring the v4 behaviour.

## v5.1.0

This is the first stable v5 release, and the first major update since v4.0.9 in April.

### Verisure OWA

The integration has been renamed from Securitas Direct to Verisure OWA.  The Lovelace cards have all picked up new names (`custom:verisure-owa-alarm-card` and so on), and the services and events have done the same (`verisure_owa.*` and `verisure_owa_*`).  Every old `securitas`-prefixed name will keep working as an alias until v6.0, so there is nothing you need to migrate today.  If you are writing new automations or dashboards, prefer the new names.

While we are on the subject, the refresh and capture *button* entities on alarm panels and cameras have been deprecated.  They have been replaced by proper service actions: `verisure_owa.refresh_alarm` targets an `alarm_control_panel`, and `verisure_owa.capture_image` targets a `camera`.  The buttons themselves still work, but they log a deprecation warning each time they are pressed, so swap your automations over to the actions when you get a chance.

### Upgrading

This is a normal HACS upgrade, and your existing config entries will upgrade in place with no entity churn.

There is one thing to watch for: passwords are no longer kept on disk.  The first time HA starts after the upgrade you may see a reauth dialog asking you to type your password in again.  The integration uses it once to mint a long-lived refresh token, and the password is then dropped from storage.

### What's new

**Smart-lock automations.**  You can now have the door lock when you arm a chosen circuit, and have the alarm disarm when you unlock from HA.  Both are configurable from the integration's Options page.  The disarm and unlock dispatch in parallel, so the door pops open without a noticeable wait.

**Activity log.**  This is a proper timeline of what the panel does, covering arms, disarms, intrusions, image requests, and power events.  It comes with a new Lovelace card and a sensor.  Actions you fire from HA are tagged with your HA user, and the panel's later polled echo of the same action is folded into the same row so that your automations do not double-fire.  Background polling is off by default, and the card pulls fresh data on demand while it is on screen.

**Sub-panels per circuit.**  If your installation has separate Interior, Perimeter, or Annex sensors, you can opt into a dedicated `alarm_control_panel` entity for each one alongside the main panel.

**Compact alarm widgets.**  There is a new alarm badge and a Mushroom-style chip, for dashboards where the full alarm card is too much.

**Peru support.**  Peru is now supported alongside the existing Argentina, Brazil, Chile, France, Ireland, Italy, Portugal, Spain, and UK markets.
