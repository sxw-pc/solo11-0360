from . import assembly, authority, changes, node, publication, readers, sources, visibility

ACTIONS = {
    "define-source": sources.define_source,
    "receive": sources.receive,
    "withdraw": sources.withdraw,
    "define-volume": assembly.define_volume,
    "authorize": authority.authorize,
    "stage": assembly.stage,
    "publish": publication.publish,
    "rollback": publication.rollback,
    "reconcile": publication.reconcile,
    "retire": publication.retire,
    "register-local-review": publication.register_review,
    "report-settlement": publication.report_settlement,
    "preview-changes": changes.preview,
    "declare-trial": visibility.declare_trial,
    "attach-receipt": visibility.attach_receipt,
    "close-trial": visibility.close_trial,
    "begin-reader": readers.begin_reader,
    "open-file": readers.open_file,
    "read-open": readers.read_open,
    "read-bundle": readers.read_bundle,
    "record-node-read": readers.record_node_read,
    "release-file": readers.release_file,
    "end-reader": readers.end_reader,
}

NODE_ACTION_HANDLERS = node.NODE_ACTIONS
