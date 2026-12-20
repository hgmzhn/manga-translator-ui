---
title: File List and Input
description: Add images, folders, or archives in the desktop translation workspace and manage the pending file tree
pageId: desktop.translation.file-list-and-input
lang: en-US
outline: [2, 4]
lastUpdated: true
---

# File List and Input

## What this part handles

This guide explains how the desktop “Translation Interface” collects, displays, and removes pending inputs: individual image files, folders, dropped paths, and supported archives/documents. The file list only manages input sources, the thumbnail tree, and selection state; output directory, workflow selection, start action, and task progress belong to [Output Directory and Workflow](./output-directory-and-workflow.md) and [Progress, Stop, and Task State](./progress-stop-and-task-state.md).

An archive can appear in the input list without having been extracted. Extraction and image discovery happen during the scan that starts the task.

## Use it on the Translation page

The file area occupies most of the page. Folder rows and image thumbnails share one continuous scrolling area without divided panels. The output directory, workflow, and start button are grouped at the bottom.

### Adding files, folders, and drops

The translation page input card has three buttons. The file dialog remembers the last open directory; after a successful selection, the directory containing the first file becomes the next starting directory.

1. Click “Add Files” and choose one or more supported images or archives in the file dialog.
2. Click “Add Folder” and choose one or more directories in the folder selector. Folder scanning recurses into child directories.
3. You can also drag files or folders into the file-list area. The Qt drop handler accepts local file URLs and sends their paths through the same input coordinator used by the buttons.
4. `Ctrl+C` / `Ctrl+V` (`Command+C` / `Command+V` on macOS) works too: copy images or folders in Explorer/Finder, then press paste on the translation page (when focus is not in a text field) or with the editor's right-hand file list focused. Both the tree and card views read local URLs from the system clipboard and emit the same `files_dropped` signal, so it is identical to dropping.
5. The same path is not added twice. Adding a parent folder supersedes separately added paths below it; adding a path already covered by a listed parent does not create another source.

With nothing selected, “Clear List” removes all input sources and the exclusion records for items in the list. Selecting images or folders changes the button to “Clear Selected”, which removes only the selected items. Removal does not delete files from disk. While a task is running, adding, removing, and clearing are rejected and a warning is logged.

### Folder rows, thumbnails, and selection removal

When you drop several folders, their names appear immediately with a “Scanning...” label. If you drop a parent folder, expand it to see the subfolders as soon as the directory walk finishes. Page counts and progress appear after the background checks finish. Expanded folders stay open.

![Names appear immediately when dropping multiple folders](/images/desktop/translation/folder-scan.png)

::: details How large folders appeared during a scan in earlier versions
![Previously the list showed only a loading message until every page had been checked](/images/desktop/translation/folder-scan-before.png)
:::

Folders retain compact tree rows with an expansion arrow, folder icon, name, and file count. Newly added folders start collapsed. Double-clicking a folder or clicking its arrow lays out its image thumbnails directly below it; subsequent folders follow in the same scrolling area. Folder progress includes completed and failed counts. Image cards show the thumbnail, file name and a translated, untranslated or failed state. Archives show an archive icon.

- Click an image to select it and double-click to open it in the editor. Checkboxes, Ctrl, and Shift support multiple selection. Opening a folder does not leave that folder selected for removal.
- Visible image thumbnails load asynchronously and use a bounded cache. A thumbnail read failure leaves the file node in place instead of turning it into a list-scan failure.
- Thumbnails have no close icon. Select items and use “Clear Selected” above the file area. Removing a folder removes its descendants; if an item is still covered by a retained parent folder, the removal is recorded as an excluded file/subfolder so the next scan does not add it again.
- Removing an item preserves other expanded directories and the current browsing position. If the item at the top of the viewport is removed, the view stays nearby; positions at the end of the list are clamped to the remaining content.
- The main page keeps the existing list visible during a rescan, then restores expanded directories, any surviving selection, and the browsing position. Adding individual images to an empty list shows a loading message.

### Empty, loading, ready, and error states

| State | UI behavior | User action |
| --- | --- | --- |
| Empty | The list shows “Drag and drop files or folders here / or click the buttons above to add” and a dashed area | Click “Add Files” or “Add Folder”, or drop local paths |
| Loading | The existing list stays visible and new folders show “Scanning...” | You can expand folders or start the task. Older scans cannot replace newer results |
| Ready | The folder tree, counts, thumbnails, and “Translated”/“Untranslated” status are visible | Select files, expand directories, or remove an item |
| Error | The list model is cleared and the specific message is shown in an error color | Correct the path or permissions and add it again; do not copy private paths from the error into a public report |

If the scan started with a task finds no valid images, the application shows “File List Empty” and “Please add image files to translate!”. An archive that cannot be extracted, or an unsupported file, is not a valid image input by itself.

## How the task runs

### From input sources to the file tree

```mermaid
flowchart TD
    A[Add file/folder/local drop] --> B[Record normalized source path]
    B --> C[Build FileCatalogSnapshot in background]
    C --> D{Extension}
    D -->|Image| E[Create image node and find translation JSON]
    D -->|Archive/document| F[Create archive node]
    C --> G[Recursively scan and naturally sort]
    G --> H[Skip manga_translator_work]
    E --> I[Update file tree and thumbnails]
    F --> I
    I --> J[Rescan and extract archives when task starts]
```

Directories use natural sorting, so `file2` comes before `file10`; duplicate sources are removed using a normalized path key. Scanning skips directories named `manga_translator_work`, preventing a previous task’s project files from becoming new input.

An image node retains its source image path and any discovered JSON path. The scanner checks `<image-dir>/manga_translator_work/json/<stem>_translations.json` first, then the legacy image-directory location. Normal image tasks also check for a nonempty result in the output directory. Text exports require the relevant text artifact. Project JSON alone does not count as a text export. Polling cannot undo an explicit failure reported during the run.

### Archive handling when a task starts

The list phase only identifies and displays archives. When a task starts, the archive extractor unpacks the archive, collects images inside it, and records a mapping from archive to its temporary extraction directory. When extraction is directed to the output directory, it also checks same-name extraction-directory conflicts and uses a separate location for a conflicting source, preserving existing files. An archive with no images, an extraction failure, or a stopped task is reported through progress/error messages.

For EPUB files the app extracts original images in reading order. If a chapter has no separate image, it renders every page of that chapter. The first run after upgrading may extract the book to a new location because older copies could have missing or repeated pages. Check the page order before reusing corrections from the old copy.

The actual relative layout for different archive contents, duplicate names, and output directories must be confirmed in practice; the page does not promise that sidecar TXT/JSON files automatically pair with paths inside an archive.

### Removal and snapshot updates

Removing a source node does not delete the original image, archive, or translation JSON from disk. When a file or folder is removed, the main logic updates its source list and exclusion sets, then the main window requests a new snapshot; the list view also immediately removes the node from its in-memory model and clears related thumbnail-cache entries. Clearing the list likewise changes only in-memory sources and exclusions and does not clean the user work directory.

## Task limitations

- An input path must exist and be readable, and an image extension must belong to the supported set. The legacy `FileService.validate_image_file()` also checks the image MIME type and read permission.
- Recursive folder scans skip `manga_translator_work`; do not treat the project directory as a fresh original-image directory.
- The file list is locked while a task runs; adding, removing, and clearing are rejected. See the next page for stop and task states.
- Large directories use background scanning and asynchronous thumbnail reads. Snapshot and thumbnail loading have cancellation/generation guards so an old scan cannot replace a new list, but disk access and thumbnails still consume CPU, memory, and I/O.
- Archive recognition is not extraction success. The contents, permissions, same-name conflicts, and temporary-directory cleanup for PDF, EPUB, CBZ, CBR, and ZIP should be confirmed with an actual run.
