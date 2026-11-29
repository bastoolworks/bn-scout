---
name: bs-scout-contribute
description: Guide contributors using agents to add BS-Scout features, device profiles, plugins or shared skills through pull requests.
---

# Contribute

Start from the current default branch and create a short-lived branch for one change. With a configured remote, fetch first and base the branch on its current default branch. Keep main reviewable. Propose changes through a pull request. Maintainers should enable required review and CI checks when hosting and CI exist.

Give your agent the site task, a synthetic example, expected before/after behaviour and the scope of permitted edits. Ask it to locate the shared workflow, make a focused change, run the relevant checks and report limitations. Review its diff, especially target identity, writes, migrations and dependencies.

For a new profile or diagnostic check, describe supported equipment and supply a synthetic input and expected result. Use an existing extension interface if one is documented. Until one exists, propose the smallest interface with an example in the PR. Extensions proposing edits must use core preview and verification. Keep site captures, credentials and customer identifiers out of fixtures.

In the PR describe the engineer’s workflow, what changed, tests executed, outstanding hardware/OS coverage and any compatibility impact. Include before/after UI evidence for visible changes. Keep scope and skill updates together. Request maintainer review before merging. An agent may prepare a local branch; publish only when authorised.

For a personal agent skill, create a uniquely named folder and SKILL.md in your user-level skill directory outside the checkout. To propose shared guidance, edit the relevant .agents/skills/<name>/SKILL.md on a branch, include a usage example in the PR and update the main skill’s routing if necessary.
