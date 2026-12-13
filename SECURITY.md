# Security policy

## Reporting a vulnerability

Please report it privately, not in a public issue:
**[Report a vulnerability](https://github.com/PhysioGit24/gaggiuino-profile-advisor/security/advisories/new)**
(GitHub private vulnerability reporting). Say what an attacker could do, how to reproduce
it, and which commit you used.

This is a personal project kept up by one person, so there is no promised response time.
Fixes go to the latest version on `main`; older versions aren't patched.

If you test against real hardware, remember it has a boiler on mains voltage. The
[simulated machine](tests/README.md) is enough for almost everything.

## Scope

This is a local tool for a trusted home network. It has no login, by design: anyone on
the network can use it. It is not meant to be reachable from the internet.

**In scope**

- A website, or anything else outside the network, getting the app to run a command.
  Every POST is checked by `refusal()` in `src/advisor/web.py`.
- Getting around the safety limits or the confirmation step when a profile is sent to the
  machine.
- Leaking an API key, a smart-plug key or personal data.
- A synced community profile, or a photo, doing more than supplying data.
- A vulnerable dependency that affects this app.

**Out of scope**

- Someone already on the home network using the app. That is the trust model.
- Installs exposed to the internet, against the instructions in the README.
- The Gaggiuino firmware and its own web interface. Report those to the
  [Gaggiuino project](https://github.com/Zer0-bit/gaggiuino).
