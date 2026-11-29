---
status: accepted
---

# Public repository for enforced CI checks

The CI check must be able to block a pull request merge and direct pushes to `main`. On a private repository on the free personal plan, GitHub returns 403 for both classic branch protection and rulesets, so a red check is only advisory. We make the repository public on the free plan instead of upgrading to GitHub Pro. The cost is that source, issues and history become public; the benefit is that the required status check can genuinely gate merges and direct pushes. We reject upgrading to Pro because the same enforcement is available without a recurring cost, and we reject an advisory-only check because it does not satisfy the must-pass requirement.
