---
# Copy this folder to skills/<your-skill-name>/ (no leading underscore) and
# edit the file there. JARVIS loads every skills/*/skill.md at each use — no
# restart needed. Keep name 2-32 lowercase letters, digits, - or _.
name: example-skill
title: Example Skill
description: One line saying what this skill does and when to use it.
---
Write the procedure here in plain Markdown, as direct instructions JARVIS
should follow when the skill is invoked ("/skills example-skill", or by asking
in conversation).

Say exactly what to check, what to produce, and how to finish. Where input
passed after the skill name should appear, write {{args}} (it is replaced by
the input, or "(no input given)").

Example: review {{args}} and return a short summary with three action items.

A skill is instructions only. It never overrides JARVIS's safety rules,
approval requirements or privacy blacklist.
