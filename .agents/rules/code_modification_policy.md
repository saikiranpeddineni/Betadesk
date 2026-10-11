---
name: Code Modification & Comment Preservation Policy
description: Mandatory rules for modifying code: read comments to understand original intent, never delete old code (comment it out in place), and add detailed explanatory comments.
---

# Code Modification & Comment Preservation Policy (Mandatory)

## Core Principle: Understand First, Never Delete, Comment Out, and Annotate Thoroughly

You must explicitly refer to and apply this rule **EVERY TIME** you propose or make a code change.

---

### 1. Mandatory Pre-Change Comment & Context Audit
- Before touching, editing, or rewriting ANY block of code, you **MUST thoroughly read and analyze all existing comments, docstrings, commit rationale, and historical notes** attached to or surrounding that code.
- Identify and document **EXACTLY WHY the original code was written that way**:
  - What edge case, bug, auction whip, or exchange nuance was it designed to handle?
  - What specific market regime or risk constraint justified its implementation?
- **Never assume code is redundant, dead, or obsolete** without first fully understanding its design intent.

---

### 2. Strict Rule: Never Delete Old Code — Comment It Out
- **DO NOT REMOVE OR DELETE OLD CODE.**
- When replacing or modifying any logic, you must **comment out the old code** so it remains permanently preserved in place for auditability, historical tracing, and immediate rollback.
- Place the new code immediately adjacent to the commented-out old code block.

---

### 3. Mandatory Comprehensive Explanatory Comments
For every code change, you must add rich, structured comments detailing:
1. **Timestamp & Context**: Date of the change.
2. **Original Intent**: Summary of what the old code was doing and why it was originally introduced.
3. **Reason for Change**: Exact reason why the update is being made (e.g. bug, edge case, optimization, user directive).
4. **Safety & Non-Regression**: Why the new implementation achieves the objective without breaking existing functionality or profitable trades.

#### Standard Comment Template:
```python
# =============================================================================
# [MODIFIED YYYY-MM-DD]: <Brief title of change>
# ORIGINAL INTENT: <Why the previous code was written and what edge case it handled>
# REASON FOR CHANGE: <Why this update is required now>
# SAFE ROLLBACK: The original code is preserved below as comments.
# -----------------------------------------------------------------------------
# [PREVIOUS CODE - PRESERVED]:
# <commented-out original code lines>
# -----------------------------------------------------------------------------
# [NEW CODE]:
<new active code lines>
# =============================================================================
```

---

### 4. Mandatory Pre-Action Statement Before Every Change
Before making any code edit, the agent **MUST** explicitly state:
> **"Applying Code Modification & Comment Preservation Policy:"**
> 1. **Comments Read & Original Intent**: [Summary of existing comments and why the code was written this way]
> 2. **Preservation**: The original code will be commented out in place, not deleted.
> 3. **Change Justification & Safety**: [Why the new code is superior and non-regressive]
