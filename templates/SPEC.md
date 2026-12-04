# Spec: <project name>

## Goal
<What should exist when this is done, and why.>

## Requirements
- <requirement 1>
- <requirement 2>

## Constraints
- <language, libraries, style, things NOT to do>

## Verification criteria
<How "done" is checked. Be concrete: the commands that must pass, behaviours the tests must cover, edge cases. Set `verify_cmd` in orchestrator/config.json to the command that runs these checks, or leave it on "auto" to have the agents choose it.>
<JS/TS projects using @paul/code-standards: `npm run standards` is also enforced as part of verification, and the lint configs and `.standards/baseline.json` must not be weakened.>
- [ ] <criterion 1>
- [ ] <criterion 2>

## Out of scope
- <things the agents should not build>
