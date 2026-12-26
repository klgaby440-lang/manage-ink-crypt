import json
import os
import sys
import uuid
from pathlib import Path
from datetime import datetime, timezone

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ["DATABASE_URL"] = "sqlite://"
os.environ["MANAGEINK_DATA_ENCRYPTION_KEY"] = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"

import main
import sync_api
from fastapi import HTTPException

# Les fonctions commerciales seules ne suffisent pas : les routes HTTP doivent
# aussi être réellement enregistrées sur l'application FastAPI.
registered_routes = {
    (method, route.path)
    for route in main.app.routes
    for method in (getattr(route, "methods", None) or set())
}
for expected_route in (
    ("POST", "/api/sync/device"),
    ("GET", "/api/sync/devices"),
    ("POST", "/api/sync/devices/revoke"),
    ("POST", "/api/sync/devices/approve"),
    ("GET", "/api/sync/integrity"),
    ("POST", "/api/sync/push"),
    ("GET", "/api/sync/pull"),
    ("GET", "/api/sync/leases"),
    ("POST", "/api/sync/leases/allocate"),
    ("POST", "/api/sync/leases/release"),
    ("GET", "/api/sync/backups"),
    ("GET", "/api/sync/backups/{backup_id}"),
    ("GET", "/api/stores/{store_id}/members"),
    ("GET", "/api/stores/{store_id}/staff"),
    ("GET", "/api/stores/{store_id}/messages"),
    ("POST", "/api/stores/{store_id}/messages"),
    ("PUT", "/api/stores/{store_id}/members/{crypt_id}"),
    ("PUT", "/api/stores/{store_id}/members/{crypt_id}/status"),
    ("POST", "/api/stores/{store_id}/leave"),
    ("GET", "/api/platform/console/overview"),
    ("GET", "/api/platform/console/stores"),
):
    assert expected_route in registered_routes, f"Missing FastAPI route: {expected_route}"
from sqlalchemy.orm import sessionmaker

engine = main.engine
main.Base.metadata.create_all(bind=engine)
Session = sessionmaker(bind=engine)
db = Session()

store_id = str(uuid.uuid4())
admin_id = "INK_SYNC_ADMIN"
manager_id = "INK_SYNC_MANAGER"
cashier_id = "INK_SYNC_CASHIER"
admin_device = str(uuid.uuid4())
manager_device = str(uuid.uuid4())
cashier_device = str(uuid.uuid4())

store = main.ManageInkStore(
    id=store_id,
    owner_crypt_id=admin_id,
    name="Test boutique",
    currency="CDF",
    is_active=1,
)
db.add(store)
db.flush()
admin_member = main.ManageInkStoreMember(
    store_id=store_id,
    crypt_id=admin_id,
    email="admin@example.test",
    full_name="Administrateur test",
    role="admin",
    status="active",
)
manager_member = main.ManageInkStoreMember(
    store_id=store_id,
    crypt_id=manager_id,
    email="manager@example.test",
    full_name="Gestionnaire test",
    role="manager_stock",
    status="active",
)
cashier_member = main.ManageInkStoreMember(
    store_id=store_id,
    crypt_id=cashier_id,
    email="cashier@example.test",
    full_name="Caissier test",
    role="cashier",
    status="active",
)
db.add_all([admin_member, manager_member, cashier_member])
db.commit()

admin_identity = {"crypt_id": admin_id, "email": "admin@example.test"}
manager_identity = {"crypt_id": manager_id, "email": "manager@example.test"}
cashier_identity = {"crypt_id": cashier_id, "email": "cashier@example.test"}

# La liste des destinataires est visible à tous les membres actifs, sans exposer les e-mails.
directory = main.list_store_staff(store_id, manager_identity, db)
assert {person["crypt_id"] for person in directory["staff"]} == {admin_id, cashier_id}
assert all("email" not in person for person in directory["staff"])

group_created = main.create_store_message(
    store_id, main.StoreMessageCreate(text="Annonce pour toute l'équipe."),
    admin_identity, db
)["message"]
private_created = main.create_store_message(
    store_id, main.StoreMessageCreate(text="Message confidentiel.", recipient_crypt_id=manager_id),
    admin_identity, db
)["message"]
admin_messages = main.list_store_messages(store_id, identity=admin_identity, db=db)["messages"]
manager_messages = main.list_store_messages(store_id, identity=manager_identity, db=db)["messages"]
cashier_messages = main.list_store_messages(store_id, identity=cashier_identity, db=db)["messages"]
assert {message["id"] for message in admin_messages} == {group_created["id"], private_created["id"]}
assert {message["id"] for message in manager_messages} == {group_created["id"], private_created["id"]}
assert {message["id"] for message in cashier_messages} == {group_created["id"]}
assert private_created["recipient_crypt_id"] == manager_id
assert all(message["text"] != "Message confidentiel." for message in cashier_messages)
stored_private = db.query(main.ManageInkStoreMessage).filter_by(id=private_created["id"]).one()
assert stored_private.body_encrypted.startswith(sync_api._ENCRYPTED_PREFIX)

for invalid_recipient in ("INK_UNKNOWN_MEMBER", admin_id):
    try:
        main.create_store_message(
            store_id,
            main.StoreMessageCreate(text="Message non autorisé.", recipient_crypt_id=invalid_recipient),
            admin_identity,
            db,
        )
        raise AssertionError("A private message accepted an invalid recipient.")
    except HTTPException as exc:
        assert exc.status_code in (404, 422)
        db.rollback()

sync_api.sync_device(sync_api.SyncDeviceRegister(
    store_id=store_id, device_id=admin_device, device_name="Caisse admin"
), admin_identity, db)
sync_api.sync_device(sync_api.SyncDeviceRegister(
    store_id=store_id, device_id=manager_device, device_name="Poste gestionnaire"
), manager_identity, db)
try:
    sync_api.sync_approve_device(sync_api.SyncDeviceApprove(
        store_id=store_id, actor_device_id=manager_device, target_device_id=cashier_device
    ), manager_identity, db)
    raise AssertionError("A stock manager was allowed to approve another device.")
except HTTPException as exc:
    assert exc.status_code == 403
    db.rollback()

# A cashier already linked as an active store member receives an approved local device automatically.
cashier_registration = sync_api.sync_device(sync_api.SyncDeviceRegister(
    store_id=store_id, device_id=cashier_device, device_name="Caisse 2"
), cashier_identity, db)
assert cashier_registration["status"] == "approved"
sync_api._device(db, store_id, cashier_device, cashier_identity)

base_snapshot = {
    "s": {"shop": "Test boutique", "cur": "FC"},
    "p": [{
        "id": 1, "n": "Peinture", "q": 10, "t": 2,
        "a": 10, "v": 15, "active": True, "barcode": ""
    }],
    "transactions": [], "movements": [], "sa": [], "pu": [],
    "db": [], "ch": [], "rh": [], "ds": [],
    "priceHistory": [], "returns": [], "losses": []
}

bootstrap_id = str(uuid.uuid4())
bootstrap = sync_api.SyncPushRequest(
    store_id=store_id,
    device_id=admin_device,
    operations=[sync_api.SyncSnapshotOperation(
        operation_id=bootstrap_id,
        base_revision=0,
        operation_type="bootstrap",
        snapshot=base_snapshot
    )]
)
first = sync_api.sync_push(bootstrap, admin_identity, db)
assert first["results"][0]["status"] == "accepted", first
assert first["revision"] == 1
encrypted_state = db.query(sync_api.ManageInkSyncState).filter_by(store_id=store_id).one()
assert encrypted_state.payload_json.startswith(sync_api._ENCRYPTED_PREFIX)
assert json.loads(sync_api._decrypt_text(encrypted_state.payload_json)) == base_snapshot
encrypted_event = db.query(sync_api.ManageInkSyncEvent).filter_by(store_id=store_id).one()
assert encrypted_event.payload_json.startswith(sync_api._ENCRYPTED_PREFIX)
replay = sync_api.sync_push(bootstrap, admin_identity, db)
assert replay["results"][0]["status"] == "duplicate", replay
assert db.query(sync_api.ManageInkSyncEvent).filter_by(store_id=store_id).count() == 1

# An idempotency key cannot be replayed with a modified payload and mistaken for success.
modified_bootstrap = {**base_snapshot, "p": [{**base_snapshot["p"][0], "q": 9}]}
modified_replay = sync_api.sync_push(sync_api.SyncPushRequest(
    store_id=store_id, device_id=admin_device,
    operations=[sync_api.SyncSnapshotOperation(
        operation_id=bootstrap_id, base_revision=0,
        operation_type="bootstrap", snapshot=modified_bootstrap
    )]
), admin_identity, db)
assert modified_replay["results"][0]["status"] == "conflict", modified_replay
assert modified_replay["results"][0]["code"] == "idempotency_key_reused", modified_replay
assert modified_replay["revision"] == 1

# The first checkout reserves six of ten units. A second device cannot reserve
# more than the four units remaining, even though both devices are online now.
request_id = str(uuid.uuid4())
allocation = sync_api.sync_allocate_leases(sync_api.SyncLeaseAllocate(
    store_id=store_id, device_id=admin_device, request_id=request_id,
    items=[sync_api.SyncLeaseItem(product_id="1", quantity=6)]
), admin_identity, db)
assert allocation["leases"][0]["allocated_qty"] == 6
allocation_replay = sync_api.sync_allocate_leases(sync_api.SyncLeaseAllocate(
    store_id=store_id, device_id=admin_device, request_id=request_id,
    items=[sync_api.SyncLeaseItem(product_id="1", quantity=6)]
), admin_identity, db)
assert allocation_replay["idempotent_replay"] is True

# Reusing the same request ID with different quantities is not an idempotent retry.
try:
    sync_api.sync_allocate_leases(sync_api.SyncLeaseAllocate(
        store_id=store_id, device_id=admin_device, request_id=request_id,
        items=[sync_api.SyncLeaseItem(product_id="1", quantity=5)]
    ), admin_identity, db)
    raise AssertionError("A reused quota request ID accepted different quantities.")
except HTTPException as exc:
    assert exc.status_code == 409
    db.rollback()

try:
    sync_api.sync_allocate_leases(sync_api.SyncLeaseAllocate(
        store_id=store_id, device_id=manager_device, target_device_id=cashier_device,
        request_id=str(uuid.uuid4()),
        items=[sync_api.SyncLeaseItem(product_id="1", quantity=5)]
    ), manager_identity, db)
    raise AssertionError("The manager was allowed to reserve more than the available stock.")
except HTTPException as exc:
    assert exc.status_code == 409
    db.rollback()

# A cashier cannot reserve stock for their own device or starve another checkout.
try:
    sync_api.sync_allocate_leases(sync_api.SyncLeaseAllocate(
        store_id=store_id, device_id=cashier_device,
        request_id=str(uuid.uuid4()),
        items=[sync_api.SyncLeaseItem(product_id="1", quantity=1)]
    ), cashier_identity, db)
    raise AssertionError("A cashier was allowed to allocate stock.")
except HTTPException as exc:
    assert exc.status_code == 403
    db.rollback()

# The manager can assign the remaining four units to the cashier's registered device.
cashier_quota_request = str(uuid.uuid4())
cashier_allocation = sync_api.sync_allocate_leases(sync_api.SyncLeaseAllocate(
    store_id=store_id, device_id=manager_device, target_device_id=cashier_device,
    request_id=cashier_quota_request,
    items=[sync_api.SyncLeaseItem(product_id="1", quantity=4)]
), manager_identity, db)
assert cashier_allocation["leases"][0]["allocated_qty"] == 4
assert cashier_allocation["leases"][0]["product_id"] == "1"
listed_devices = sync_api.sync_list_devices(store_id, manager_identity, db)
assert {row["device_id"] for row in listed_devices["devices"]} == {admin_device, manager_device, cashier_device}

timestamp = datetime.now(timezone.utc).isoformat()
sale_id = str(uuid.uuid4())
movement_id = str(uuid.uuid4())
sale_line = {
    "productId": 1, "productName": "Peinture", "qty": 2,
    "unitPrice": 14, "costUnit": 10, "total": 28,
    "delta": -2, "stockBefore": 10, "stockAfter": 8
}
movement = {
    "id": movement_id, "transactionId": sale_id,
    "productId": 1, "productName": "Peinture", "qty": 2,
    "delta": -2, "unitPrice": 14, "total": 28,
    "stockBefore": 10, "stockAfter": 8,
    "date": timestamp[:10], "time": "10:00:00", "at": timestamp
}
sale_snapshot = {
    **base_snapshot,
    "p": [{**base_snapshot["p"][0], "q": 8}],
    "transactions": [{
        "id": sale_id, "type": "sale", "lines": [sale_line],
        "total": 28, "date": timestamp[:10], "time": "10:00:00", "at": timestamp
    }],
    "movements": [movement],
    "sa": [{
        "id": str(uuid.uuid4()), "transactionId": sale_id, "productId": 1,
        "n": "Peinture", "q": 2, "unitPrice": 14, "costUnit": 10,
        "costTotal": 20, "t": 28, "d": timestamp[:10], "h": "10:00:00"
    }]
}
sale_operation_id = str(uuid.uuid4())
sale_request = sync_api.SyncPushRequest(
    store_id=store_id, device_id=admin_device,
    operations=[sync_api.SyncSnapshotOperation(
        operation_id=sale_operation_id, base_revision=1,
        operation_type="snapshot", snapshot=sale_snapshot
    )]
)
sale_ack = sync_api.sync_push(sale_request, admin_identity, db)
assert sale_ack["results"][0]["status"] == "accepted", sale_ack
assert sale_ack["revision"] == 2

# An active stock manager can sync a sale and a purchase without device quotas.
manager_sale_id = str(uuid.uuid4())
manager_sale_line = {
    "productId": 1, "productName": "Peinture", "qty": 1,
    "unitPrice": 15, "costUnit": 10, "total": 15,
    "delta": -1, "stockBefore": 8, "stockAfter": 7
}
manager_sale_snapshot = {
    **sale_snapshot,
    "p": [{**sale_snapshot["p"][0], "q": 7}],
    "transactions": sale_snapshot["transactions"] + [{
        "id": manager_sale_id, "type": "sale", "lines": [manager_sale_line],
        "total": 15, "date": timestamp[:10], "time": "10:01:00", "at": timestamp
    }],
    "movements": sale_snapshot["movements"] + [{
        **movement, "id": str(uuid.uuid4()), "transactionId": manager_sale_id,
        "qty": 1, "delta": -1, "unitPrice": 15, "total": 15,
        "stockBefore": 8, "stockAfter": 7
    }],
    "sa": sale_snapshot["sa"] + [{
        "id": str(uuid.uuid4()), "transactionId": manager_sale_id, "productId": 1,
        "n": "Peinture", "q": 1, "unitPrice": 15, "costUnit": 10,
        "costTotal": 10, "t": 15, "d": timestamp[:10], "h": "10:01:00"
    }]
}
manager_sale = sync_api.sync_push(sync_api.SyncPushRequest(
    store_id=store_id, device_id=manager_device,
    operations=[sync_api.SyncSnapshotOperation(
        operation_id=str(uuid.uuid4()), base_revision=2,
        operation_type="snapshot", snapshot=manager_sale_snapshot
    )]
), manager_identity, db)
assert manager_sale["results"][0]["status"] == "accepted", manager_sale
assert manager_sale["revision"] == 3

purchase_id = str(uuid.uuid4())
purchase_line = {
    "productId": 1, "productName": "Peinture", "qty": 2,
    "unitPrice": 12, "costUnit": 10, "total": 24,
    "delta": 2, "stockBefore": 7, "stockAfter": 9
}
manager_purchase_snapshot = {
    **manager_sale_snapshot,
    "p": [{**manager_sale_snapshot["p"][0], "q": 9}],
    "transactions": manager_sale_snapshot["transactions"] + [{
        "id": purchase_id, "type": "purchase", "lines": [purchase_line],
        "total": 24, "date": timestamp[:10], "time": "10:05:00", "at": timestamp
    }],
    "movements": manager_sale_snapshot["movements"] + [{
        **movement, "id": str(uuid.uuid4()), "transactionId": purchase_id,
        "qty": 2, "delta": 2, "unitPrice": 12, "total": 24,
        "stockBefore": 7, "stockAfter": 9
    }],
    "pu": [{
        "id": str(uuid.uuid4()), "transactionId": purchase_id, "productId": 1,
        "n": "Peinture", "q": 2, "unitPrice": 12, "t": 24,
        "d": timestamp[:10], "h": "10:05:00"
    }]
}
manager_purchase = sync_api.sync_push(sync_api.SyncPushRequest(
    store_id=store_id, device_id=manager_device,
    operations=[sync_api.SyncSnapshotOperation(
        operation_id=str(uuid.uuid4()), base_revision=3,
        operation_type="snapshot", snapshot=manager_purchase_snapshot
    )]
), manager_identity, db)
assert manager_purchase["results"][0]["status"] == "accepted", manager_purchase
assert manager_purchase["revision"] == 4

# Replaying the original sale remains idempotent.
sale_replay = sync_api.sync_push(sale_request, admin_identity, db)
assert sale_replay["results"][0]["status"] == "duplicate", sale_replay
assert sale_replay["revision"] == 4

# Two independent devices sell from the same base snapshot. The second stale
# cashier event must be rebased onto the latest canonical stock, not overwrite it.
cashier_sale_id = str(uuid.uuid4())
cashier_sale_line = {
    "productId": 1, "productName": "Peinture", "qty": 3,
    "unitPrice": 15, "costUnit": 10, "total": 45,
    "delta": -3, "stockBefore": 10, "stockAfter": 7
}
cashier_base_snapshot = sync_api._project_snapshot_for_member(base_snapshot, cashier_member)
cashier_stale_snapshot = {
    **cashier_base_snapshot,
    "p": [{**cashier_base_snapshot["p"][0], "q": 7}],
    "transactions": [{
        "id": cashier_sale_id, "type": "sale", "lines": [cashier_sale_line],
        "total": 45, "date": timestamp[:10], "time": "10:02:00", "at": timestamp
    }],
    "movements": [{
        "id": str(uuid.uuid4()), "transactionId": cashier_sale_id,
        "productId": 1, "productName": "Peinture", "qty": 3,
        "delta": -3, "unitPrice": 15, "total": 45,
        "stockBefore": 10, "stockAfter": 7,
        "date": timestamp[:10], "time": "10:02:00", "at": timestamp
    }],
    "sa": [{
        "id": str(uuid.uuid4()), "transactionId": cashier_sale_id, "productId": 1,
        "n": "Peinture", "q": 3, "unitPrice": 15, "costUnit": 10,
        "costTotal": 30, "t": 45, "d": timestamp[:10], "h": "10:02:00"
    }]
}
cashier_stale_operation_id = str(uuid.uuid4())
cashier_stale_request = sync_api.SyncPushRequest(
    store_id=store_id, device_id=cashier_device,
    operations=[sync_api.SyncSnapshotOperation(
        operation_id=cashier_stale_operation_id, base_revision=1,
        operation_type="snapshot", snapshot=cashier_stale_snapshot
    )]
)
cashier_stale_ack = sync_api.sync_push(cashier_stale_request, cashier_identity, db)
assert cashier_stale_ack["results"][0]["status"] == "accepted", cashier_stale_ack
assert cashier_stale_ack["revision"] == 5
canonical_after_concurrent = json.loads(sync_api._decrypt_text(
    db.query(sync_api.ManageInkSyncState).filter_by(store_id=store_id).one().payload_json
))
assert canonical_after_concurrent["p"][0]["q"] == 6, canonical_after_concurrent["p"]
assert {row["id"] for row in canonical_after_concurrent["transactions"]} == {
    sale_id, manager_sale_id, purchase_id, cashier_sale_id
}
# The exact same stale request is idempotent and cannot decrement stock twice.
cashier_stale_replay = sync_api.sync_push(cashier_stale_request, cashier_identity, db)
assert cashier_stale_replay["results"][0]["status"] == "duplicate", cashier_stale_replay
assert cashier_stale_replay["revision"] == 5

# A stale sale with an existing transaction ID but modified content is rejected.
tampered_stale = {
    **cashier_stale_snapshot,
    "transactions": [{**cashier_stale_snapshot["transactions"][0], "total": 999}]
}
tampered_ack = sync_api.sync_push(sync_api.SyncPushRequest(
    store_id=store_id, device_id=cashier_device,
    operations=[sync_api.SyncSnapshotOperation(
        operation_id=str(uuid.uuid4()), base_revision=1,
        operation_type="snapshot", snapshot=tampered_stale
    )]
), cashier_identity, db)
assert tampered_ack["results"][0]["status"] == "conflict", tampered_ack
assert tampered_ack["revision"] == 5


# Cashiers may not purchase stock, even though they receive the product catalogue.
cashier_purchase_id = str(uuid.uuid4())
cashier_purchase_line = {
    "productId": 1, "productName": "Peinture", "qty": 1,
    "unitPrice": 12, "costUnit": 10, "total": 12,
    "delta": 1, "stockBefore": 6, "stockAfter": 7
}
cashier_member = sync_api._member(db, store_id, cashier_identity)[1]
cashier_base_snapshot = sync_api._project_snapshot_for_member(manager_purchase_snapshot, cashier_member)
cashier_purchase_snapshot = {
    **cashier_base_snapshot,
    "p": [{**cashier_base_snapshot["p"][0], "q": 10}],
    "transactions": cashier_base_snapshot["transactions"] + [{
        "id": cashier_purchase_id, "type": "purchase", "lines": [cashier_purchase_line],
        "total": 12, "date": timestamp[:10], "time": "10:06:00", "at": timestamp
    }],
    "movements": cashier_base_snapshot["movements"] + [{
        **movement, "id": str(uuid.uuid4()), "transactionId": cashier_purchase_id,
        "qty": 1, "delta": 1, "unitPrice": 12, "total": 12,
        "stockBefore": 9, "stockAfter": 10
    }]
}
cashier_purchase = sync_api.sync_push(sync_api.SyncPushRequest(
    store_id=store_id, device_id=cashier_device,
    operations=[sync_api.SyncSnapshotOperation(
        operation_id=str(uuid.uuid4()), base_revision=5,
        operation_type="snapshot", snapshot=cashier_purchase_snapshot
    )]
), cashier_identity, db)
assert cashier_purchase["results"][0]["status"] == "rejected", cashier_purchase
assert cashier_purchase["revision"] == 5

# A stale revision is reported as a conflict, without deleting local records.
stale = sync_api.sync_push(sync_api.SyncPushRequest(
    store_id=store_id, device_id=cashier_device,
    operations=[sync_api.SyncSnapshotOperation(
        operation_id=str(uuid.uuid4()), base_revision=1,
        operation_type="snapshot", snapshot=manager_purchase_snapshot
    )]
), cashier_identity, db)
assert stale["results"][0]["status"] == "conflict", stale
assert stale["revision"] == 5

# Returning seven units is invalid because only six units have been sold.
return_id = str(uuid.uuid4())
return_line = {
    "productId": 1, "productName": "Peinture", "qty": 7,
    "unitPrice": 10, "costUnit": 10, "total": 70,
    "delta": 7, "stockBefore": 6, "stockAfter": 13
}
return_snapshot = {
    **canonical_after_concurrent,
    "p": [{**canonical_after_concurrent["p"][0], "q": 13}],
    "transactions": canonical_after_concurrent["transactions"] + [{
        "id": return_id, "type": "return", "lines": [return_line],
        "total": 70, "date": timestamp[:10], "time": "10:10:00", "at": timestamp
    }],
    "movements": canonical_after_concurrent["movements"] + [{
        **movement, "id": str(uuid.uuid4()), "transactionId": return_id,
        "qty": 7, "delta": 7, "unitPrice": 10, "total": 70,
        "stockBefore": 6, "stockAfter": 13
    }]
}
oversized_return = sync_api.sync_push(sync_api.SyncPushRequest(
    store_id=store_id, device_id=admin_device,
    operations=[sync_api.SyncSnapshotOperation(
        operation_id=str(uuid.uuid4()), base_revision=5,
        operation_type="snapshot", snapshot=return_snapshot
    )]
), admin_identity, db)
assert oversized_return["results"][0]["status"] == "conflict", oversized_return
assert oversized_return["revision"] == 5

# Only administrators can add a product.
new_product_snapshot = {
    **canonical_after_concurrent,
    "p": canonical_after_concurrent["p"] + [{
        "id": 2, "n": "Rouleau", "q": 5, "t": 1,
        "a": 3, "v": 7, "active": True, "barcode": ""
    }]
}
product_add = sync_api.sync_push(sync_api.SyncPushRequest(
    store_id=store_id, device_id=admin_device,
    operations=[sync_api.SyncSnapshotOperation(
        operation_id=str(uuid.uuid4()), base_revision=5,
        operation_type="snapshot", snapshot=new_product_snapshot
    )]
), admin_identity, db)
assert product_add["results"][0]["status"] == "accepted", product_add
assert product_add["revision"] == 6

# Role projections expose only the catalogue and data each member needs.
admin_member = sync_api._member(db, store_id, admin_identity)[1]
manager_member = sync_api._member(db, store_id, manager_identity)[1]
cashier_member = sync_api._member(db, store_id, cashier_identity)[1]
admin_view = sync_api._project_snapshot_for_member(new_product_snapshot, admin_member)
manager_view = sync_api._project_snapshot_for_member(new_product_snapshot, manager_member)
cashier_view = sync_api._project_snapshot_for_member(new_product_snapshot, cashier_member)
assert admin_view == new_product_snapshot
assert manager_view["p"][0]["a"] == new_product_snapshot["p"][0]["a"]
assert manager_view["pu"] == new_product_snapshot["pu"]
assert not manager_view["db"]
assert all(tx["type"] in {"sale", "purchase", "return", "loss", "opening", "adjustment"} for tx in manager_view["transactions"])
assert "a" not in cashier_view["p"][0]
assert cashier_view["p"][0]["n"] == new_product_snapshot["p"][0]["n"]
assert cashier_view["p"][0]["q"] == new_product_snapshot["p"][0]["q"]
assert cashier_view["pu"] == []
assert cashier_view["db"] == []
assert all(tx["type"] == "sale" for tx in cashier_view["transactions"])

# An active cashier's first device is approved automatically after membership.
registered_cashier = sync_api.sync_device(sync_api.SyncDeviceRegister(
    store_id=store_id, device_id=str(uuid.uuid4()), device_name="Test cashier device"
), cashier_identity, db)
assert registered_cashier["status"] == "approved", registered_cashier

# A durable encrypted server backup follows every accepted snapshot.
backup = db.query(sync_api.ManageInkSyncBackup).filter_by(store_id=store_id).one()
assert backup.revision == 6
assert backup.payload_json.startswith(sync_api._ENCRYPTED_PREFIX)
assert json.loads(sync_api._decrypt_text(backup.payload_json)) == new_product_snapshot
assert backup.checksum == sync_api._checksum(sync_api._decrypt_text(backup.payload_json))

# Legacy plaintext sync rows are encrypted during the startup migration.
encrypted_state.payload_json = sync_api._json(base_snapshot)
encrypted_state.checksum = sync_api._checksum(base_snapshot)
db.commit()
converted = sync_api._migrate_legacy_sync_payloads(db)
assert converted >= 1
assert encrypted_state.payload_json.startswith(sync_api._ENCRYPTED_PREFIX)
assert json.loads(sync_api._decrypt_text(encrypted_state.payload_json)) == base_snapshot

# Restore the latest commercial snapshot after the plaintext-migration test.
# The aggregate endpoint must be tested against current synchronized data.
latest_raw = sync_api._json(new_product_snapshot)
encrypted_state.payload_json = sync_api._encrypt_text(latest_raw)
encrypted_state.checksum = sync_api._checksum(latest_raw)
db.commit()

# Administrators can list all staff and promote another active member directly.
staff = main.manageink_members(store_id, admin_identity, db)
assert {m["crypt_id"] for m in staff["members"]} == {admin_id, manager_id, cashier_id}
assert all("status" in m for m in staff["members"])
try:
    main.manageink_members(store_id, manager_identity, db)
    raise AssertionError("A stock manager was allowed to see the full staff list.")
except HTTPException as exc:
    assert exc.status_code == 403

promoted = main.update_manageink_member_role(
    store_id, cashier_id, main.StoreMemberRoleUpdate(role="admin"), admin_identity, db
)
assert promoted["role"] == "admin"
# The former administrator can lower their role only after another administrator exists.
demoted = main.update_manageink_member_role(
    store_id, admin_id, main.StoreMemberRoleUpdate(role="cashier"), cashier_identity, db
)
assert demoted["role"] == "cashier"
# The remaining administrator cannot demote themself or remove the final admin role.
try:
    main.update_manageink_member_role(
        store_id, cashier_id, main.StoreMemberRoleUpdate(role="cashier"), cashier_identity, db
    )
    raise AssertionError("The final administrator was allowed to demote themself.")
except HTTPException as exc:
    assert exc.status_code == 409
    db.rollback()

# Staff management prevents a member from editing their own role.
try:
    main.update_manageink_member_role(
        store_id, cashier_id, main.StoreMemberRoleUpdate(role="manager_stock"), cashier_identity, db
    )
    raise AssertionError("An administrator was allowed to edit their own role.")
except HTTPException as exc:
    assert exc.status_code == 409
    db.rollback()

# Session security: untrusted origins, missing CSRF token and wrong token are rejected.
from types import SimpleNamespace

def _csrf_request(origin="https://manageink.onrender.com", cookie="", header="", method="POST", referer=""):
    return SimpleNamespace(
        method=method,
        headers={"origin": origin, "referer": referer, "x-manageink-csrf": header},
        cookies={"manageink_csrf": cookie} if cookie else {}
    )

assert main._is_legacy_unscoped_path("/api/stock")
assert main._is_legacy_unscoped_path("/api/stock/7")
assert main._is_legacy_unscoped_path("/api/sales/checkout")
assert not main._is_legacy_unscoped_path("/api/sync/push")
main._validate_request_origin(_csrf_request(method="GET"), require_csrf=False)
for req in (
    _csrf_request(origin="https://evil.invalid", cookie="same", header="same"),
    _csrf_request(cookie="same", header="wrong"),
    _csrf_request(cookie="same", header=""),
):
    try:
        main._validate_request_origin(req, require_csrf=True)
        raise AssertionError("Invalid origin or CSRF token was accepted.")
    except HTTPException as exc:
        assert exc.status_code == 403
csrf = "same-origin-csrf-token"
main._validate_request_origin(_csrf_request(cookie=csrf, header=csrf), require_csrf=True)

main.initialize_database()
assert db.query(main.ManageInkSchemaMigration).filter_by(version=10).count() == 1
assert db.query(main.ManageInkStoreMessage).count() == 2
message_columns = {column["name"] for column in main.inspect(engine).get_columns("manageink_store_messages")}
assert "recipient_crypt_id" in message_columns

integrity = sync_api.sync_integrity(store_id, cashier_identity, db)
assert integrity["status"] == "ok", integrity
assert integrity["snapshot"]["valid"] is True
assert integrity["backups"]["valid"] == integrity["backups"]["total"]
assert integrity["events"]["decryptable"] == integrity["events"]["total"]

# Revoking a lost till prevents future sync and releases unused reserved units.
second_admin_device = str(uuid.uuid4())
sync_api.sync_device(sync_api.SyncDeviceRegister(
    store_id=store_id, device_id=second_admin_device, device_name="Appareil admin sécurisé"
), cashier_identity, db)
revoke = sync_api.sync_revoke_device(sync_api.SyncDeviceRevoke(
    store_id=store_id, actor_device_id=second_admin_device, target_device_id=cashier_device
), cashier_identity, db)
assert revoke["ok"] is True
assert db.query(sync_api.ManageInkStockLease).filter_by(
    store_id=store_id, device_id=cashier_device, status="revoked"
).count() >= 1
try:
    sync_api._device(db, store_id, cashier_device, cashier_identity)
    raise AssertionError("A revoked device was allowed to sync.")
except HTTPException as exc:
    assert exc.status_code == 403
    db.rollback()

try:
    sync_api.sync_revoke_device(sync_api.SyncDeviceRevoke(
        store_id=store_id, actor_device_id=manager_device, target_device_id=second_admin_device
    ), manager_identity, db)
    raise AssertionError("A stock manager was allowed to revoke devices.")
except HTTPException as exc:
    assert exc.status_code == 403
    db.rollback()

print("ManageInk sync, encryption, personnel, device security and integrity tests: OK")
db.close()


os.environ["MANAGEINK_PLATFORM_SECRET"] = "test-manageink-platform-secret-0123456789abcdef"
platform_report = sync_api.manageink_platform_console_overview(
    "test-manageink-platform-secret-0123456789abcdef", db
)
assert platform_report["status"] == "ok"
assert platform_report["stores_active"] == 1
assert platform_report["unique_active_users"] == 3
assert platform_report["unique_products"] >= 1
assert any(row["name"] == "Peinture" and row["currency"] == "CDF" for row in platform_report["products"])
assert platform_report["sales_count_total"] == 3, platform_report
assert platform_report["purchase_count_total"] == 1
assert platform_report["commercial_by_currency"]["CDF"]["sales_amount"] == 88
assert platform_report["commercial_by_currency"]["CDF"]["purchase_amount"] == 24
assert platform_report["commercial_by_currency"]["CDF"]["inventory_purchase_value"] > 0
assert platform_report["commercial_by_currency"]["CDF"]["inventory_sale_value"] > 0
assert "store_id" not in platform_report
assert "owner_crypt_id" not in json.dumps(platform_report)
assert '"crypt_id"' not in json.dumps(platform_report)
try:
    sync_api.manageink_platform_console_overview("bad-key", db)
    raise AssertionError("An invalid platform secret was accepted.")
except HTTPException as exc:
    assert exc.status_code == 403
    db.rollback()

main.update_manageink_member_status(
    store_id, manager_id, main.StoreMemberStatusUpdate(status="inactive"),
    cashier_identity, db
)
inactive = db.query(main.ManageInkStoreMember).filter_by(store_id=store_id, crypt_id=manager_id).one()
assert inactive.status == "inactive"
main.update_manageink_member_status(
    store_id, manager_id, main.StoreMemberStatusUpdate(status="active"),
    cashier_identity, db
)
assert inactive.status == "active"


# /api/health is a readiness check and must return a failure if PostgreSQL is down.
ready = main.health()
assert ready["status"] == "ok" and ready["database"] == "connected"
original_connect = main.engine.connect
main.engine.connect = lambda: (_ for _ in ()).throw(RuntimeError("database offline"))
try:
    try:
        main.health()
        raise AssertionError("/api/health reported success while PostgreSQL was unavailable.")
    except HTTPException as exc:
        assert exc.status_code == 503
finally:
    main.engine.connect = original_connect

wake_response = main.wake()
assert wake_response.status_code == 204


# Restore the shop owner to administrator so the test does not strand
# the shop when the non-owner administrator leaves.
main.update_manageink_member_role(
    store_id, admin_id, main.StoreMemberRoleUpdate(role="admin"), cashier_identity, db
)

# Voluntary shop leave revokes only the departing member and their devices,
# removes their workspace shortcut, and permits a voluntary rejoin as cashier.
cashier_workspace = main.ManageInkWorkspace(owner_crypt_id=cashier_id, name="Espace du caissier")
db.add(cashier_workspace)
db.flush()
db.add(main.ManageInkWorkspaceStore(
    workspace_id=cashier_workspace.id, store_id=store_id, added_by_crypt_id=cashier_id
))
cashier_rejoin_device_id = str(uuid.uuid4())
cashier_sync_device = sync_api.ManageInkSyncDevice(
    store_id=store_id, device_id=cashier_rejoin_device_id, crypt_id=cashier_id,
    device_name="Téléphone du caissier", approved_at=datetime.utcnow()
)
db.add(cashier_sync_device)
db.commit()
left = main.leave_manageink_store(store_id, cashier_identity, db)
left_member = db.query(main.ManageInkStoreMember).filter_by(store_id=store_id, crypt_id=cashier_id).one()
assert left["status"] == "left"
assert left_member.status == "left"
assert cashier_sync_device.revoked_at is None
try:
    sync_api._member(db, store_id, cashier_identity)
    raise AssertionError("A former member retained sync access after leaving.")
except HTTPException as exc:
    assert exc.status_code == 403
    db.rollback()
assert db.query(main.ManageInkWorkspaceStore).filter_by(
    workspace_id=cashier_workspace.id, store_id=store_id
).count() == 0
rejoined = main.join_manageink_store(
    cashier_workspace.id, main.WorkspaceStoreJoin(store_id=store_id), cashier_identity, db
)
assert rejoined["store"]["role"] == "cashier"
assert left_member.status == "active"
assert db.query(main.ManageInkWorkspaceStore).filter_by(
    workspace_id=cashier_workspace.id, store_id=store_id
).count() == 1
resumed_device = sync_api.sync_device(
    sync_api.SyncDeviceRegister(store_id=store_id, device_id=cashier_rejoin_device_id, device_name="Téléphone du caissier"),
    cashier_identity, db
)
assert resumed_device["ok"] is True

# The store owner cannot leave and strand the shop.
try:
    main.leave_manageink_store(store_id, admin_identity, db)
    raise AssertionError("The store owner was allowed to leave.")
except HTTPException as exc:
    assert exc.status_code == 409
    db.rollback()


# CRYPT Console shop directory is protected and returns only shop references and INK links.
console_secret = "manageink-console-test-secret-" + ("x" * 32)
os.environ["MANAGEINK_PLATFORM_SECRET"] = console_secret
directory = sync_api.manageink_platform_console_stores(
    platform_key=console_secret, query="", limit=20, offset=0, db=db
)
assert directory["status"] == "ok"
assert directory["stores"][0]["store_id"] == store_id
assert directory["stores"][0]["owner_crypt_id"] == admin_id
assert any(member["crypt_id"] == manager_id for member in directory["stores"][0]["members"])
assert all("email" not in member and "full_name" not in member for member in directory["stores"][0]["members"])
try:
    sync_api.manageink_platform_console_stores(
        platform_key="wrong", query="", limit=20, offset=0, db=db
    )
    raise AssertionError("The ManageInk shop directory accepted an invalid console key.")
except HTTPException as exc:
    assert exc.status_code == 403
