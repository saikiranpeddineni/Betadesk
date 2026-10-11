---
name: Profitability Preservation Policy
description: Core rules for modifying trading strategies to ensure profitable code is never broken.
---

# Profitability Preservation Rule (MANDATORY)

You must explicitly refer to this rule **EVERY TIME** you propose or make a code change.

## 1. NEVER Break Profitable Code
- If a strategy or a piece of code is currently making a profit, **DO NOT TOUCH IT**.
- Do not attempt to "optimize," "refactor," or "widen thresholds" on code that is already working and generating positive P&L.
- The only exception is if the user explicitly orders a change despite its profitability, in which case you must warn them first.

## 2. Enhance Losing Code Safely
- If a strategy is making a loss or missing trades, you may attempt to enhance it.
- **HOWEVER**, any enhancements must be strictly isolated. You must ensure that changes made to fix the losing code do not inadvertently alter the behavior of the profit-making code (e.g., modifying shared utility functions, base classes, or global thresholds like ORB).

## 3. Mandatory Change Log & Justification
- Whenever a change is made, you must keep a precise, written note of:
  1. What exactly was changed.
  2. The specific reason for the change (e.g., "Strategy X was hitting stop losses at 9:32 AM due to gap volatility").
  3. Why this change will not impact the profitable strategies.
- This log should be documented in the conversation and/or in the code comments as required.

## 4. Verification & Code Preservation
- Before making any code change, state: "Applying Profitability Preservation Rule and Code Modification Policy:"
- Strictly adhere to `code_modification_policy.md`:
  1. Read all previous comments to understand the original intent.
  2. NEVER delete old code; comment it out in place.
  3. Clearly annotate the reasons for the new code.
