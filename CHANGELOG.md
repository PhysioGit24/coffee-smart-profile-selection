# Changelog

## v1.0.0 (December 2026)

The first public release. Development started in September 2026. The public history starts
from a single commit, because the earlier one held home network details.

### Recommending a profile

- Recommends a brewing profile for a coffee, with a confidence level, the reasons and
  alternatives. It scores profiles by what they do, not by name.
- Suggests temperature, dose, yield and ratio, which you can override once, per coffee or
  always.
- Builds a profile to fit the coffee, offered beside the library's closest match.
- Compares the whole library against one coffee and draws what each profile would do.
- Narrows a few of its starting numbers from your own rated shots, within fixed limits.
- Saves your coffees, and can fill in the form from a photo of the bag (optional, needs
  your own API key).
- Measures roast level from a photo of the grounds beside a reference card.

### On the machine

- Sends a profile named after the coffee, after a preview and a confirmation. Values
  outside the safe limits are refused.
- Records pressure, flow, temperature and weight live while a shot is pulled.
- Diagnoses a shot from its curve, your rating and a word on the taste, and names one
  change to make next.
- Switches the machine on and off through a Tuya smart plug (optional), and cuts the power
  after 45 minutes without activity.
- Lists shots from the machine's memory card and can import them. This hasn't imported a
  shot from a real machine yet.

### Running it

- A web page for phone and computer, and the `recommend` command.
- Installs with one Docker command and fetches the profile library by itself.

### Fixed before release

- **Yield:** the app saved the highest weight on the scale, which could include the cup.
  It now finds the coffee arriving, and no longer throws away shots because of weight left
  on the scale.
- **Security:** commands sent from other websites are refused, including through DNS
  rebinding.

### Project

- Tests, a dependency check and a CodeQL scan run on every pull request and every push to
  `main`, with actions pinned to commits and CI dependencies pinned by hash.
- Added a case study, a security policy, a contributing guide and a roadmap.
