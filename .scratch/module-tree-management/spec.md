# 组与子模块结构管理（Module Tree Management）

Status: ready-for-agent

## Problem Statement

Users currently cannot create submodules, rename existing groups or submodules, move or merge submodules within a group, or delete unused groups or submodules from the cards workspace. When AI extraction, Markdown question bank import, or collection cleanup leaves behind unwanted or misspelled modules, there is no in-app way to reorganize the hierarchy, scatter cards out of an obsolete submodule, or remove empty nodes. In addition, the cards page UI currently uses the non-canonical term "目录" instead of the domain glossary's "组" and "子模块".

## Solution

Provide full structural management for groups and submodules directly in the cards workspace while preserving strict group isolation:

- Users can create top-level groups from the module panel header and create submodules under any existing group or submodule via a row action menu.
- Users can rename any group or submodule (cascading path updates to all descendants) and move or merge any submodule within its own group, with clear confirmation showing how many cards, submodules, and already-synced Anki notes will be affected.
- Users can delete empty groups and submodules (zero child submodules and zero cards; groups must also have no bound RSS feeds or sync target mappings), while historical merge aliases attached to an emptied node are safely detached without losing their group scope.
- Users can batch-move selected cards to another module within the same group from the cards list toolbar so non-empty submodules can be emptied before deletion.
- Conflicting "目录" copy in the cards workspace is replaced with glossary-aligned "组与模块" terminology.

## User Stories

1. As a cardmine user, I want to create a new top-level group from the cards page, so that I do not have to navigate to the posts page just to start a new question bank scope.
2. As a cardmine user, I want to create a submodule under an existing group or submodule, so that I can prepare or refine my knowledge hierarchy manually.
3. As a cardmine user, I want module names to reject empty strings, slashes, double colons, overly long names, and duplicate sibling names, so that module paths and Anki deck names never collide or break on round-trip sync.
4. As a cardmine user, I want to rename a submodule, so that I can fix typos or refine topic names without recreating cards.
5. As a cardmine user, I want renaming a module or group to automatically update the paths of all its descendant submodules, so that the hierarchy remains consistent.
6. As a cardmine user, I want to rename a top-level group, so that its root name and corresponding Anki deck prefix stay accurate while keeping its RSS feeds and sync target bindings intact.
7. As a cardmine user, I want to move a submodule to a different parent within the same group (including promoting it directly under the group root), so that I can reorganize deep or misplaced branches.
8. As a cardmine user, I want the system to prevent moving a submodule into itself or one of its own descendants, so that the tree can never form a cycle.
9. As a cardmine user, I want the system to prevent moving a submodule across different groups or merging two top-level groups, so that group-level deduplication, feeds, and sync target isolation are never violated.
10. As a cardmine user, I want moving a submodule onto a parent that already has a same-named child, or explicitly merging a submodule into another submodule in the same group, to recursively merge cards, merge aliases, and child submodules into the target and remove the empty source node, so that duplicate branches can be consolidated cleanly.
11. As a cardmine user, I want a confirmation prompt showing the number of affected cards, submodules, and Anki-synced cards before a rename, move, or merge proceeds, so that I understand the downstream impact before committing.
12. As a cardmine user, I want module renames, moves, and merges to execute as local database transactions without immediately calling AnkiConnect, and let the next push sync update Anki decks, so that organizing modules works offline and independently of target Anki availability.
13. As a cardmine user, I want to delete an empty submodule (zero cards and zero child submodules), so that I can clean up unused or leftover nodes.
14. As a cardmine user, I want deleting an empty module to automatically clear historical merge-alias module references (`module_id` set to null while keeping `group_id`), so that invisible merge history never blocks deleting a module that shows zero cards in the tree.
15. As a cardmine user, I want the system to block deleting any non-empty module with a clear explanation of remaining cards or child submodules, so that I never accidentally lose card organization or leave cards uncategorized.
16. As a cardmine user, I want the system to block deleting a top-level group if it still has bound RSS feeds with posts or Anki sync target mappings, while empty manual-import placeholder feeds are cleaned up automatically, so that active collection sources and peer sync configurations cannot become orphaned.
17. As a cardmine user, I want to batch-move a selection of cards to another module within the same group from the cards list toolbar, so that I can redistribute cards out of a module before deleting it.
18. As a cardmine user, I want batch card moving to reject selections spanning multiple groups with a clear message, so that cross-group deduplication boundaries are respected.
19. As a cardmine user, I want the cards page UI and active filter selection to automatically recover when the currently selected module is renamed, merged, or deleted, so that the card list never gets stuck on a stale filter.
20. As a cardmine user, I want historical review-undo operations to succeed gracefully even if a card's or alias's original module was later deleted, so that deleting obsolete modules does not break undo history.
21. As a cardmine user, I want the cards workspace UI copy to use glossary terms ("组与模块" instead of "模块目录"), so that the interface matches the project's domain language.

## Implementation Decisions

- **Domain alignment and ADRs**: All behavior and terminology follow the glossary definitions of 组（Group） and 子模块（Submodule）, ADR-0006 (group-scoped collection and deduplication), and ADR-0017 (empty-only deletion, alias detachment, strict group boundary, and local-transaction Anki deck propagation).
- **Module API expansion**: Extend the modules API router with operations to create submodules, rename nodes, move or merge submodules within a group, query/preview move-or-merge impact counts (affected cards, child submodules, synced Anki notes, and whether a name collision triggers merge), and delete empty nodes.
- **Validation rules**: Name validation is shared across group creation, submodule creation, and renaming: strip whitespace, require non-empty, maximum 40 characters, disallow `/` and `::`, and disallow duplicate names under the same parent (`parent_id IS ?` / `parent_id = ?`).
- **Cascading path updates**: Renaming or moving a node recomputes `path` for the node and its entire descendant subtree inside a single database transaction.
- **Same-group move & recursive merge**:
  - Top-level groups cannot be moved under another node or merged with each other.
  - Submodules can only move to a target parent (or merge target) whose root group matches the source submodule's root group, and cannot move to themselves or any descendant.
  - When moving under a parent where a same-named sibling already exists, or when explicitly invoking merge into a target module in the same group, execute a recursive merge inside one transaction: reassign direct cards and merge aliases to the target module, recursively merge colliding child modules (or reparent non-colliding children), recompute paths, and delete the emptied source node.
  - Provide a dry-run or preview response (or impact endpoint) so the UI can display exact counts of affected cards, submodules, and linked Anki notes before confirmation.
- **Empty-only deletion**:
  - A module can be deleted only when it has zero direct child modules and zero cards referencing it (`knowledge_point.module_id`).
  - If the node is a top-level group (`parent_id IS NULL`), deletion is also blocked if any RSS feed (`feed.group_id`) with posts or sync target mapping (`group_target.group_id`) still references it. Empty manual-import placeholder feeds (`manual://` with zero posts) do not block deletion and are removed with the group.
  - Upon deletion, update any historical `kp_alias` rows pointing to that `module_id` to `NULL` (preserving `group_id` unchanged) before deleting the module row.
- **Batch card module move**:
  - Add a batch endpoint accepting a non-empty list of card IDs and a target `module_id`.
  - Verify all existing cards belong to the same `group_id` and match the target module's root group; reject cross-group selections with an HTTP 400/409 error explaining that batch move is restricted to the same group.
  - Update `module_id` and `updated_at` in one transaction for cards not already in the target module, returning updated/skipped/missing counts consistent with existing batch ready/archive endpoints.
- **Undo snapshot resilience**:
  - Update the review undo restore helper so that when restoring a `knowledge_point` or `kp_alias` snapshot whose recorded `module_id` no longer exists in the `module` table, it falls back safely (setting `module_id` to `NULL` or valid group fallback without violating foreign-key constraints).
- **Cards page UI updates**:
  - Replace "模块目录" / "目录加载失败" wording with "组与模块" / "模块加载失败".
  - Add a "+ 新建组" trigger in the module panel header and an inline `⋯` action menu on every module tree row (visible on hover/focus and accessible on touch devices) offering: 新建子模块, 重命名, 移动 / 合并到…, and 删除.
  - Add modal/prompt flows for creating, renaming, moving/merging (with same-group target selector, collision/merge notice, and affected card/Anki counts), and deleting (disabling or explaining blockers when non-empty or bound to feeds/targets).
  - Add a "移动模块" button to the card list batch toolbar, opening a same-group module picker modal for the selected cards.
  - Refresh the module tree and card list after mutations, clearing `state.moduleId` if the active filter node was deleted or merged away (or redirecting filter to the merge target).

## Testing Decisions

- **What makes a good test**: Assert only external observable behavior through HTTP API responses, persisted database state queried via public reads or clean assertions, and static frontend contracts; avoid asserting internal helper structure or exact SQL query strings.
- **Primary testing seam**: Use the FastAPI `TestClient` against an isolated temporary data directory and initialized SQLite database (matching the existing web API contract test pattern). Exercise all module lifecycle and batch card move behaviors end-to-end through `/api/modules` and `/api/cards` endpoints:
  - Name validation failures (empty, `/`, `::`, length > 40, duplicate sibling).
  - Group & submodule creation, rename (including descendant path updates and Anki-synced impact counts).
  - Same-group move, cycle prevention, cross-group move rejection, group-to-group merge rejection, and recursive merge (cards + `kp_alias` + nested children consolidated and source removed).
  - Empty-only delete rules: succeeding when zero cards and zero children even if historical `kp_alias.module_id` existed (verifying `kp_alias.module_id` becomes `NULL` while `group_id` remains), and failing with clear messages when cards, children, RSS feeds with posts, or `group_target` bindings exist; empty manual-import placeholder feeds do not block and are deleted with the group.
  - Batch card move endpoint: same-group bulk reassignment and cross-group rejection.
- **Secondary existing seams**:
  - Review undo resilience: using the existing review test seam, delete a module after a card merge/split snapshot is recorded and verify undo restores without failing on missing `module_id`.
  - Frontend static and syntax checks: extend coverage via the existing static HTML/JS contract test (ensuring all new DOM IDs and static assets in the cards page match) and `node --check`.

## Out of Scope

- Manual ordering (`sort`) or drag-and-drop reordering of groups and submodules in the UI.
- Cross-group moving of submodules or merging two top-level groups.
- Automatic cascading deletion or archiving of cards when deleting a non-empty module.
- Immediate synchronous calls to AnkiConnect during module rename/move/merge operations.
- Changes to AI extraction prompts, Markdown/apkg importer behavior, or card detail page single-card module dropdown beyond staying compatible with the updated `/api/modules` tree.

## Further Notes

- Remember that deleting a module only touches `module` rows and clears `kp_alias.module_id`; `group_id` on `kp_alias` remains intact so group-scoped silent deduplication continues functioning properly.
- Cards whose module path changes will be moved to the updated deck on the next Anki push sync per existing peer sync rules.
