# Undo and Redo of the cuts in the Grid

Removing cuts and changing their order can be undone and redone (issue #121). This page holds the product decisions and how they are met. In the code: `core/src/komadirector/project/history.py` (the steps), `project/undo.py` (Undo and Redo), `cuts.remove_cuts` (what a removal takes along); in the page `app/ui/src/workspaces/arrange/cutUndo.ts` and `useCutUndo.ts`.

## Decisions

| Question | Decision |
| --- | --- |
| What is a step | A removal of cuts and a change of their order, also one the assistant made. The assistant has no Undo of its own. An order that changes nothing is no step. |
| How many | The last 50 (`MAX_STEPS`). A new step ends Redo. |
| When the steps end | **Close, opening another project (or the same one again) and a restart of the app or the core end them.** Save as keeps them, as it keeps the opening. They are in memory only; `project.json` does not change. |
| Other changes in between | They stay. Undo puts back only what the step took away. |
| When it does not fit any more | Nothing is written and the user reads why. There is never half an undo, and no newer text is lost. Once the change that is in the way is taken back, the step works again. |
| A job that fills a gap | A removal, and its Redo, is refused while an unfinished generate, motion or upscale job makes something for a gap that would go. The message names the job and says that it can be cancelled. Splits have the same rule. |
| The question before a removal | None: the notice after it offers Undo. |
| Notices | After a removal made in the Grid "Removed 2 cuts" with **Undo** and **Dismiss**; none after a change of the order. Only the removal just made has one: after any Undo, Redo or other change of the cuts no older removal gets a notice again. The keys and the menu reach those steps. |
| Keys pressed fast | No Undo or Redo waits. While a removal, a move, an Undo or a Redo is on its way, the keys, the menu and the notice do nothing. **The cost: a second Ctrl+Z pressed before the first is answered is lost, and so is one pressed before a removal is answered; the user presses again.** In return no press acts later than it was meant: after the Grid was left, after a request failed, or on a change from elsewhere. |
| Text fields | With the focus in a text field, the keys and the Edit menu undo its text, never the cuts. |
| Top bar | No Undo button. |

Not part of it yet: duplicate, splits and preprocessing steps, an import as a step (its notice keeps its own Undo), the mask editor's history in the Edit menu, and steps that outlive a restart.

## What a removal takes along

The cuts with their preprocessing steps; every gap beside them, also an inactive one, with the gaps inside it (prompt, intent, class, note, transition, runs, choices, clip); the keys in those gaps; the timeline items of all of these with the author's edits; the link from a page split to its cut; the names of the last prompt writes (`promptWrites`). A step keeps these parts with their places in their lists, so an Undo with nothing changed in between gives the same project again.

No file is deleted. **Clean up candidates** keeps the files an Undo would bring back into use (`CutHistory.files`), and a new key never takes the id of a removed one.

## When a step does not fit

Undo checks that the order of the cuts, the items of the timeline (only if the removal took some) and the page splits of the removed cuts are as the step left them. So an import, a duplicate, splits or a rebuilt timeline stand in the way. Redo checks the order, and for a removal that the returned cuts, the gaps beside them, their keys and their edited timeline items are as the Undo left them (`pages.cut_work`; what the app computes by itself does not count).

A prompt written meanwhile for the pair that became neighbours stays saved as an inactive gap after the Undo.

A build can move a key that is too early for the images before it ([plan §7](../plan.md#7-video-production-flow), rule 5). Keys that stayed keep their new offsets after an Undo; returned keys have the offsets they had. When a build does nothing to a returned cut but move its keys, it renews the markers of the steps for Redo (`CutHistory.keys_placed`), so it does not stand in the way. It does so only for a cut whose work was unchanged right before the build: a key time the user saved is always newer work, also without a timeline. Otherwise Redo is refused, for example after a build that also dropped an edited length, or for a step further back whose cut got another returned cut as its neighbour.

Every save checks that the project could be opened again. When it refuses an Undo or Redo, the project, its file and the steps stay as they were.

A preprocessing result that arrives while its cut is removed is not put on the cut. The step can be run again.

## API

The project view names the next steps in `undo` and `redo`: `step` (its id), `kind` (`remove` or `order`), `cuts` (the removed ones) and `blocked` (why it cannot run now, or null). `POST /cuts/undo` and `POST /cuts/redo` take `{step}` and answer the project. An id that is not the next one, or a step that does not fit, is 409 `UndoConflictError`; a job in the way is 409 `CutJobError`. A step has a new id each time it is undone or redone, so a late or repeated request never acts on another one.

## In the page

`Mod+Z`, `Mod+Shift+Z` and `Mod+Y` act while Arrange shows the Grid and no dialog is open. A press acts at once on the step that is shown and sends its id, so the core refuses it when another step has become the next one. While a removal, move, Undo or Redo is on its way (`useCutChanges`), until its answer is drawn, a press does nothing and the menu items and the notice's Undo are off. Moves and removals wait for each other, so they reach the core in the order they were made; one that waits counts as on its way. A step that is shown as blocked is not sent; the page says its reason. What was sent is never called back. The page keeps the step that its own last removal made (`removed` in `useCutUndoState`); the notice is shown while that is the next step and can run, and ends for good when something else comes after it (`noticeOver`). A removal that the assistant made has no notice. The page names the Edit menu's disabled items with the File menu's (`menu.setDisabled`): on in a text field, else on only in the Grid when the next step can run now. In the page split view, the mask editor (which keeps its own keys), Fill and Timeline both are off outside text fields. The focus is watched without a state of the page (`watchTextFocus`): drawing the page when a press on a button takes the focus could move the button away and lose the click. A click on the menu that names another opening than the one shown is not run, and the user is told, as for the project commands. While the page still reads the project there is no step to act on, and the menu undoes only text. A click on the menu in a text field runs the browser's own undo (`document.execCommand`), because a page has no other way to it.

An untitled project whose cuts were all removed still counts as having content (`hasContent`) while the removal can be undone, so Close asks first.
