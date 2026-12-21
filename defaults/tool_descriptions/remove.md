Delete a file or directory. Directories go with everything in them.
Symlinks are deleted as symlinks; what they point to is left alone.
{{#if undo}}
Paths up to `UNDO_SNAPSHOT_BYTES_MAX` are snapshotted first, so `undo` can restore them.
A larger path is deleted with no snapshot; the result says `undo` cannot restore it.
{{/if}}

<!--parameters-->

### path

File or directory path to delete.
