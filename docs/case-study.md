# Case study: an espresso advisor, built by directing AI agents

I own a Gaggia Classic with a [Gaggiuino](https://gaggiuino.com/) controller, and I
wanted to stop guessing which brewing profile to use for each new bag of coffee. I set
the goals and made the product decisions. AI coding agents (Claude) wrote the code. This
page covers what we built, what I chose to leave out, what went wrong, and how I kept
agents in check around a machine with a boiler in it.

![From a coffee bag to a recommended profile, a shot and a diagnosis](images/demo.gif)

*Demo coffee, simulated machine.*

## The problem

A Gaggiuino turns a home espresso machine into a programmable one. It can run dozens of
profiles, each a different recipe of pressure, flow and temperature over time. That
leaves the owner with two questions the machine doesn't answer:

1. **New bag:** which of these profiles suits this coffee?
2. **Bad shot:** what is the one thing to change next?

The usual answer is a rough rule ("dark roast, classic profile"), then trial and error.
Each failed try costs a dose of good coffee, and the reasoning is forgotten by the next
bag.

## Who it's for

Gaggiuino owners who buy different coffees and want a sensible first shot. So far it has
had one real user, me, on one machine. I built it for my own daily use first and am
publishing it so others can try it. Whether it works as well for them is still an open
question.

## What it does

- **Recommends a profile and explains why.** You enter what's on the bag. It scores
  every profile by what that profile does, not by its name, and gives its reasons.
- **Sends it to the machine,** after showing what will change and asking.
- **Records the shot and diagnoses it.** You rate it and add a word like "sour", and it
  names one change, because changing three things at once teaches you nothing.

## Where AI belongs in the product, and where it doesn't

The app uses an AI model for one optional job: reading a photo of the bag into the form.
That is a messy input problem, and the user reviews the result before anything happens.

The recommendation itself uses fixed rules. I had almost no data on which shots turned
out well, so a trained model would have been guessing while looking clever. Rules can
also be explained, and the explanation is the product. They work offline, cost nothing to
run and give the same answer twice.

## What I chose not to build

| Left out | Why |
|---|---|
| **A hosted version on Vercel** | I raised this one myself, wondering if it would be easier to publish that way. But a server on the internet can't reach a machine on a home network, and recording shots needs a program that is always on. It would also need accounts and a database. The real problem was a hard install, so we solved that: it now starts with one Docker command. A public page that only recommends could still make sense later. |
| **A learning model** | There's too little data. It is kept as a separate future project that would start from this tool's recommendations. |
| **Control of the machine's own settings,** such as how the boiler is regulated | The app sends profiles, which include a brew temperature within safe limits, and nothing else. A bug in a coffee tool should not be able to change how a boiler is controlled. |
| **Automatic sending** | Recommending and acting are separate steps. A person always confirms. |

## The bug that taught me the most

The app said one of my shots weighed 250 g. A normal one is about 37 g.

The agent's first explanation was that I wasn't zeroing the scale. It was plausible and
wrong. When we looked at the full recorded curve the next day, the shot had ended at
37.3 g. The app was saving the *highest* weight it saw, and that included the cup itself,
before the scale zeroed. The scale was right and the app was asking it the wrong question.

The same mistake was hiding a worse one. Weight left on the scale could make the app
decide a shot was over after five seconds and throw the recording away. Over three months
it had discarded 118 recordings and kept 38. Some of the 118 were only rinses, but we
can't tell how many.

The fix was to look for coffee *arriving*: it lands gradually, while a cup being put down
is a jump. Twelve old shots were corrected from their saved curves, with the originals
backed up. The next three real shots read 36.5, 36.8 and 37.6 g. The old code would have
recorded two of them as about 115 g and 165 g.

What I took from it:

- **Wrong data that looks normal is worse than missing data.** Every diagnosis built on
  those weights was suspect, and nothing had crashed.
- **An AI's first explanation is a hypothesis.** Ask what evidence would prove it wrong.
- **Keep the raw data.** The old shots could be repaired only because the whole curve was
  saved, not just the total.
- **Passing tests prove only what they model.** Twice, a feature passed every test and
  failed on the real machine, because the simulated machine was more forgiving than the
  real one. Each time we fixed the simulator along with the code.

## How I worked with the agents

I described outcomes, reviewed results in plain language and made the calls that were
mine to make. The agents investigated, wrote code and tests, and reported back. Standing
rules live in [`CLAUDE.md`](../CLAUDE.md), which an agent reads before it starts.

**Rules written down, then enforced in code.** A sentence in a prompt can be missed, so
the important ones are also checks:

| Rule | What enforces it |
|---|---|
| Never send to the machine without a yes | Dry run by default, then a confirmation that shows the change |
| Nothing outside safe limits | Temperature, pressure and flow are checked before sending |
| Never test on the real machine | Automated tests run against a simulated one |
| No personal data in the repo | Coffees, shots and settings are ignored by git, and a check on my computer blocks the old history from being pushed |

**Three catches from preparing to publish:**

- **Any website could have controlled my machine.** I asked whether the code was good
  enough for GitHub. The review found that a malicious page open in my browser could have
  sent commands to the app. The app now refuses them, and a test keeps it that way.
- **My email was about to become public.** I asked whether anyone could see my email
  address in my commits. They could have: merging on GitHub's website had put it in the
  history. I deleted that repository, which was still private, and started a new one.
- **"Low risk" wasn't good enough.** The agent was comfortable leaving a few home network
  addresses in old commit messages. I wasn't, and asked for none at all. The public
  history therefore starts from a single clean commit, and the full one stays on my
  computer.

In two of those three, a plain question from me started the fix. The agents were quick
and thorough on what they were asked to check. Deciding what to ask, and what level of
risk was acceptable, stayed my job.

## What I don't know yet

- **I skip the rating step.** I've recorded 48 shots and rated 8, none since September.
  The diagnosis depends on ratings, so a whole half of the product is sitting
  nearly unused. Before adding to it, I'd find out whether rating is too much work or just badly
  timed.
- **It's unproven beyond me.** One machine, one firmware version, one person's taste.
- **I haven't measured whether the recommendations are better** than picking a profile
  by habit. That needs ratings too.

If you own a Gaggiuino and try it, an issue saying where the first recommendation was
wrong would help the most.
