# AI GitHub Maintenance Rules

## Purpose
This file defines mandatory maintenance rules for any AI or engineer who changes the payroll bot.

## Mandatory Rule
After every bot change, the GitHub repository must be updated so that the remote repository stays current with the real server project state.

## What Must Be Updated After Every Change
1. Push all code changes to GitHub.
2. Update documentation when behavior, workflow, business rules, approvals, statuses, or integrations change.
3. Record the reason for the change, not only the code diff.
4. Keep the repository description of the project aligned with production behavior.
5. Make sure the current bot workflow is understandable from GitHub without reverse-engineering the code.

## Required Documentation Scope
When changes are made, update the relevant files in the repository, including when needed:
- `README.md` for visible product and operator documentation.
- `PROJECT.md` for AI-oriented architecture, workflow, and business rules.
- Additional root markdown files if a change needs dedicated explanation.

## Always Document
For every meaningful bot change, document:
- what changed
- why it changed
- what bug, limitation, or business need caused it
- whether workflows changed for employee, manager, or admin
- whether approval logic changed
- whether duplicate-handling rules changed
- whether Friday/overtime behavior changed
- whether Google Sheets structure or interpretation changed
- whether deployment or runtime behavior changed

## Workflow Expectations
If a process changes, documentation must describe the new real workflow end-to-end, for example:
- how an employee submits a shift
- how overtime is added
- whether overtime can be submitted separately later
- what is allowed for Friday submissions
- what managers see in pending review
- how statuses move through the system

## Git Discipline
- Do not leave production-only changes on the server without updating GitHub.
- Do not make silent logic changes without documenting them.
- Do not treat GitHub as optional backup; it is the current project source of truth.
- After finishing a change, commit with a message that reflects the real purpose of the change.

## Change Summary Standard
Each update should make it possible to answer these questions from GitHub:
- What changed?
- Why was it necessary?
- How does the bot behave now?
- What process or business rule is different now?

## Minimum Completion Checklist
Before a task is considered complete:
- code is updated
- GitHub is updated
- documentation is updated
- workflow changes are described
- reasons for the change are captured

## Current Important Note
As of 2026-03-19, Friday duplicate blocking was relaxed so Friday submissions can be entered more than once for the same employee and date. This was done because users may first submit a Friday shift and later submit a separate Friday overtime request for the same date.
