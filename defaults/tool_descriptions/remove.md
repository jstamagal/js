Move a file or directory to the trash, or delete it with `permanent=true`.
The configured `TRASH_BYTES_MAX` is the size limit for trashing.
With `REMOVE_TRASH off`, every removal deletes directly, even with `permanent=false`.
Confirm with the operator before permanently deleting a path over the size limit.
{{#if undo}}
Removal snapshots paths at or below `TRASH_BYTES_MAX` for `undo`.
Permanent deletion above the limit cannot be undone.
{{/if}}
Symlinks are removed as symlinks. Use `permanent=true` to delete directly
when the trash is missing or fails.

<!--parameters-->

### path

File or directory path to delete.

### permanent

Delete directly without using the trash.
