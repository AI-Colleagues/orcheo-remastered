# Migrate an external mailbox adapter

The standalone orcheo-mail-adapter hosting command has been retired. Existing
external adapter connections remain supported for their pinned reviewed
workflows while the operator migrates them. Direct agent mailbox tools use
Stalwart connections.

Follow [Direct Stalwart mail](stalwart.md) to enroll a new connection. Review
and publish replacement workflow revisions, update triggers, and verify
synthetic reads and an explicitly approved test send. Existing revisions keep
their original connection. Review pending and uncertain sends before
disconnecting the old connection. Revoke its provider grant and retire the
external service according to its operator procedures. Keep the original
connection available until any unknown outcomes have been reconciled.
