# Spec: <project name>

## Goal
<What should exist when this is done, and why.>

## Requirements
- <requirement 1>
- <requirement 2>

## Constraints
- <language, libraries, style, things NOT to do>
- <File size and structure, if the work touches a file near or over an enforced file-size limit: plan its split by responsibility as its own task or run, or name the cohesive pieces to extract. Don't let "this file must not grow" force a hasty extraction mid-feature. If a split is called for, say what each new file is responsible for.>

## Verification criteria
<How "done" is checked. Be concrete: the commands that must pass, behaviours the tests must cover, edge cases. Set `verify_cmd` in orchestrator/config.json to the command that runs these checks, or leave it on "auto" to have the agents choose it.>
<JS/TS projects using @paul/code-standards: `npm run standards` is also enforced as part of verification, and the lint configs and `.standards/baseline.json` must not be weakened.>
<For each requirement, the test layer that proves it (unit / integration / E2E). List any new E2E test with a one-line justification, or say "no new E2E".>
- [ ] <criterion 1>
- [ ] <criterion 2>

## Out of scope
- <things the agents should not build>
