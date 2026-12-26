"""ManageInk sync API: store-scoped revisions, idempotent snapshots and stock leases."""
import base64
import copy
import hashlib
import hmac
import json
import os
import uuid
from datetime import datetime, timedelta
from typing import List

from cryptography.fernet import Fernet, InvalidToken

from fastapi import Depends, Header, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import Column, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint, func, or_, text
from sqlalchemy.orm import Session

from main import (
    app, Base, ManageInkStore, ManageInkStoreMember, ManageInkSchemaMigration,
    CURRENT_SCHEMA_VERSION, SessionLocal, current_crypt_identity, get_db
)

SYNC_MAX_SNAPSHOT_BYTES = 2 * 1024 * 1024
SYNC_BATCH_LIMIT = 25
SYNC_BACKUP_RETENTION_DAYS = 30
_ENCRYPTED_PREFIX = "mi-fernet:v1:"


def _fernet():
    secret = os.getenv("MANAGEINK_DATA_ENCRYPTION_KEY", "").strip()
    if not secret:
        raise RuntimeError("MANAGEINK_DATA_ENCRYPTION_KEY est absent : écriture commerciale chiffrée refusée.")
    try:
        raw = bytes.fromhex(secret) if len(secret) == 64 else None
        key = base64.urlsafe_b64encode(raw) if raw is not None else secret.encode("ascii")
        return Fernet(key)
    except (ValueError, TypeError, UnicodeEncodeError) as exc:
        raise RuntimeError("MANAGEINK_DATA_ENCRYPTION_KEY doit être une clé Fernet valide ou 32 octets hexadécimaux.") from exc


def _encrypt_text(value):
    if value is None:
        return value
    value = str(value)
    if value.startswith(_ENCRYPTED_PREFIX):
        return value
    token = _fernet().encrypt(value.encode("utf-8")).decode("ascii")
    return _ENCRYPTED_PREFIX + token


def _decrypt_text(value):
    if value is None or not str(value).startswith(_ENCRYPTED_PREFIX):
        return value  # compatibilité temporaire avec les anciennes lignes non chiffrées
    token = str(value)[len(_ENCRYPTED_PREFIX):].encode("ascii")
    try:
        return _fernet().decrypt(token).decode("utf-8")
    except (InvalidToken, UnicodeDecodeError, ValueError) as exc:
        raise RuntimeError("Impossible de déchiffrer une donnée ManageInk : clé incorrecte ou contenu altéré.") from exc


def _migrate_legacy_sync_payloads(db):
    converted = 0
    for model in (ManageInkSyncState, ManageInkSyncEvent, ManageInkSyncBackup):
        for row in db.query(model).all():
            if row.payload_json and not row.payload_json.startswith(_ENCRYPTED_PREFIX):
                row.payload_json = _encrypt_text(row.payload_json)
                converted += 1
    db.commit()
    return converted


@app.on_event("startup")
def encrypt_existing_sync_payloads():
    if not os.getenv("MANAGEINK_DATA_ENCRYPTION_KEY"):
        print("ManageInk : chiffrement serveur désactivé, clé MANAGEINK_DATA_ENCRYPTION_KEY manquante.", flush=True)
        return
    db = SessionLocal()
    try:
        converted = _migrate_legacy_sync_payloads(db)
        print(f"ManageInk : chiffrement des données de synchronisation vérifié ({converted} ligne(s) migrée(s)).", flush=True)
    except Exception as exc:
        db.rollback()
        print(f"ManageInk : migration de chiffrement échouée ({type(exc).__name__}).", flush=True)
    finally:
        db.close()


class ManageInkSyncState(Base):
    __tablename__ = "manageink_sync_states"
    store_id = Column(String(36), ForeignKey("manageink_stores.id", ondelete="CASCADE"), primary_key=True)
    revision = Column(Integer, nullable=False, default=0)
    payload_json = Column(Text, nullable=False)
    checksum = Column(String(64), nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, nullable=False)


class ManageInkSyncDevice(Base):
    __tablename__ = "manageink_sync_devices"
    __table_args__ = (UniqueConstraint("store_id", "device_id", name="uq_manageink_sync_device"),)
    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    store_id = Column(String(36), ForeignKey("manageink_stores.id", ondelete="CASCADE"), nullable=False, index=True)
    device_id = Column(String(36), nullable=False)
    crypt_id = Column(String(68), nullable=False, index=True)
    device_name = Column(String(100), nullable=False, default="Appareil")
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    last_seen_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    approved_at = Column(DateTime, nullable=True)
    revoked_at = Column(DateTime, nullable=True)


class ManageInkSyncEvent(Base):
    __tablename__ = "manageink_sync_events"
    __table_args__ = (
        UniqueConstraint("store_id", "event_id", name="uq_manageink_sync_event_idempotency"),
        UniqueConstraint("store_id", "revision", name="uq_manageink_sync_event_revision"),
        Index("ix_manageink_sync_events_cursor", "store_id", "revision"),
    )
    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    store_id = Column(String(36), ForeignKey("manageink_stores.id", ondelete="CASCADE"), nullable=False, index=True)
    event_id = Column(String(36), nullable=False)
    device_id = Column(String(36), nullable=False)
    revision = Column(Integer, nullable=False)
    base_revision = Column(Integer, nullable=False)
    event_type = Column(String(24), nullable=False)
    payload_json = Column(Text, nullable=False)
    checksum = Column(String(64), nullable=False)
    actor_crypt_id = Column(String(68), nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)


class ManageInkStockLease(Base):
    __tablename__ = "manageink_stock_leases"
    __table_args__ = (
        UniqueConstraint("store_id", "request_id", "product_id", name="uq_manageink_stock_lease_request"),
        Index("ix_manageink_stock_lease_reserve", "store_id", "product_id", "status"),
    )
    id = Column(String(36), primary_key=True)
    store_id = Column(String(36), ForeignKey("manageink_stores.id", ondelete="CASCADE"), nullable=False, index=True)
    device_id = Column(String(36), nullable=False, index=True)
    product_id = Column(String(80), nullable=False)
    request_id = Column(String(36), nullable=False)
    allocated_qty = Column(Integer, nullable=False)
    remaining_qty = Column(Integer, nullable=False)
    status = Column(String(16), nullable=False, default="active")
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, nullable=False)


class ManageInkSyncBackup(Base):
    __tablename__ = "manageink_sync_backups"
    __table_args__ = (UniqueConstraint("store_id", "backup_date", name="uq_manageink_sync_backup_day"),)
    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    store_id = Column(String(36), ForeignKey("manageink_stores.id", ondelete="CASCADE"), nullable=False, index=True)
    revision = Column(Integer, nullable=False)
    backup_date = Column(String(10), nullable=False)
    payload_json = Column(Text, nullable=False)
    checksum = Column(String(64), nullable=False)
    created_by_crypt_id = Column(String(68), nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)


class SyncDeviceRegister(BaseModel):
    store_id: str
    device_id: str
    device_name: str = Field(default="Appareil", min_length=1, max_length=100)


class SyncDeviceRevoke(BaseModel):
    store_id: str
    actor_device_id: str
    target_device_id: str


class SyncDeviceApprove(BaseModel):
    store_id: str
    actor_device_id: str
    target_device_id: str


class SyncSnapshotOperation(BaseModel):
    operation_id: str
    base_revision: int = Field(ge=0)
    operation_type: str
    snapshot: dict


class SyncPushRequest(BaseModel):
    store_id: str
    device_id: str
    operations: List[SyncSnapshotOperation]


class SyncLeaseItem(BaseModel):
    product_id: str
    quantity: int = Field(gt=0, le=1_000_000)


class SyncLeaseAllocate(BaseModel):
    store_id: str
    device_id: str
    target_device_id: str = ""
    request_id: str
    items: List[SyncLeaseItem]


class SyncLeaseRelease(BaseModel):
    store_id: str
    device_id: str
    lease_ids: List[str]


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _checksum(value):
    raw = value if isinstance(value, str) else _json(value)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _is_admin(member):
    return member.role in ("owner", "admin")


def _member(db, store_id, identity):
    store = db.query(ManageInkStore).filter_by(id=store_id, is_active=1).first()
    if not store:
        raise HTTPException(status_code=404, detail="Boutique introuvable ou inactive.")
    member = db.query(ManageInkStoreMember).filter_by(
        store_id=store_id, crypt_id=identity["crypt_id"], status="active"
    ).first()
    if not member:
        raise HTTPException(status_code=403, detail="Vous n'êtes pas membre actif de cette boutique.")
    return store, member


def _device(db, store_id, device_id, identity):
    try:
        uuid.UUID(device_id)
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(status_code=422, detail="Identifiant d'appareil invalide.")
    row = db.query(ManageInkSyncDevice).filter_by(store_id=store_id, device_id=device_id).first()
    if not row or row.crypt_id != identity["crypt_id"] or row.revoked_at:
        raise HTTPException(status_code=403, detail="Cet appareil n'est pas enregistré ou a été révoqué.")
    if not row.approved_at:
        raise HTTPException(status_code=403, detail="Cet appareil attend l'approbation de l'administrateur.")
    row.last_seen_at = datetime.utcnow()
    return row


def _snapshot_json(snapshot):
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get("p", []), list):
        raise HTTPException(status_code=422, detail="Instantané local invalide.")
    for name in ("transactions", "movements", "sa", "pu", "db", "ch", "rh", "ds"):
        if name in snapshot and not isinstance(snapshot[name], list):
            raise HTTPException(status_code=422, detail="Collection locale invalide : " + name)
    raw = _json(snapshot)
    if len(raw.encode("utf-8")) > SYNC_MAX_SNAPSHOT_BYTES:
        raise HTTPException(status_code=413, detail="Instantané trop volumineux (limite 2 Mo).")
    return raw


def _can_manage_stock(member):
    return member.role in ("owner", "admin", "manager_stock")


def _allowed_transaction_types(member):
    if _is_admin(member):
        return None
    if member.role == "manager_stock":
        return {"sale", "purchase", "return", "loss", "opening", "adjustment"}
    return {"sale"}


def _public_settings(snapshot):
    settings = snapshot.get("s", {}) if isinstance(snapshot, dict) else {}
    return {key: settings[key] for key in ("shop", "tel", "adr", "cur") if key in settings}


def _project_role_row(name, row, member):
    projected = copy.deepcopy(row)
    if member.role == "cashier":
        if name == "transactions":
            for line in projected.get("lines", []) or []:
                line.pop("costUnit", None)
                line.pop("costTotal", None)
        elif name == "movements":
            projected.pop("costUnit", None)
        elif name == "sa":
            projected.pop("costUnit", None)
            projected.pop("costTotal", None)
    return projected


def _project_snapshot_for_member(snapshot, member):
    """Return only the store data the active member's role may read."""
    if _is_admin(member):
        return copy.deepcopy(snapshot)
    allowed = _allowed_transaction_types(member) or set()
    transactions = [
        _project_role_row("transactions", row, member)
        for row in snapshot.get("transactions", [])
        if isinstance(row, dict) and row.get("type") in allowed
    ]
    transaction_ids = {str(row.get("id")) for row in transactions}
    movements = [
        _project_role_row("movements", row, member)
        for row in snapshot.get("movements", [])
        if isinstance(row, dict) and str(row.get("transactionId")) in transaction_ids
    ]
    cashier = member.role == "cashier"
    if cashier:
        product_fields = ("id", "n", "q", "t", "v", "active", "barcode")
        products = [
            {key: value for key, value in product.items() if key in product_fields}
            for product in snapshot.get("p", [])
        ]
    else:
        products = copy.deepcopy(snapshot.get("p", []))
    projected = {
        "p": products,
        "s": _public_settings(snapshot),
        "transactions": transactions,
        "movements": movements,
        "sa": [_project_role_row("sa", row, member) for row in snapshot.get("sa", [])],
        "pu": [] if cashier else copy.deepcopy(snapshot.get("pu", [])),
        "db": [],
        "rh": [],
        "ds": [],
        "ch": [],
    }
    # Do not expose finance, debtors, supplier or private-chat collections to stock staff.
    if not cashier and "priceHistory" in snapshot:
        projected["priceHistory"] = copy.deepcopy(snapshot["priceHistory"])
    return projected


def _merge_role_snapshot(previous, incoming, member):
    """Merge a role-scoped client snapshot into the canonical full store snapshot."""
    if _is_admin(member):
        return copy.deepcopy(incoming)

    allowed_types = _allowed_transaction_types(member) or set()
    result = copy.deepcopy(previous)
    old_products = {
        str(row.get("id")): row for row in previous.get("p", [])
        if isinstance(row, dict) and row.get("id") is not None
    }
    incoming_products = {
        str(row.get("id")): row for row in incoming.get("p", [])
        if isinstance(row, dict) and row.get("id") is not None
    }
    if set(incoming_products) - set(old_products):
        raise HTTPException(status_code=403, detail="Le catalogue de la boutique ne peut être créé ou supprimé depuis ce rôle.")
    updated_products = []
    for product_id, old_product in old_products.items():
        product = copy.deepcopy(old_product)
        if product_id in incoming_products and "q" in incoming_products[product_id]:
            product["q"] = incoming_products[product_id]["q"]
        updated_products.append(product)
    result["p"] = updated_products

    new_transaction_ids = set()
    for name in ("transactions", "movements", "sa", "pu"):
        if name == "pu" and member.role != "manager_stock":
            continue
        old_rows = _by_id(previous.get(name, []))
        incoming_rows = _by_id(incoming.get(name, []))
        combined = list(old_rows.values())
        for key, row in incoming_rows.items():
            if key in old_rows:
                visible_old = _project_role_row(name, old_rows[key], member)
                if row != visible_old:
                    raise HTTPException(status_code=409, detail="Une donnée déjà synchronisée a été modifiée : " + name + ".")
                continue
            if name == "transactions":
                transaction_type = str(row.get("type", ""))
                if transaction_type not in allowed_types:
                    raise HTTPException(status_code=403, detail="Cette transaction n'est pas autorisée pour votre rôle.")
                new_transaction_ids.add(key)
                row = copy.deepcopy(row)
                if member.role == "cashier" and transaction_type == "sale":
                    for line in row.get("lines", []) or []:
                        product = old_products.get(str(line.get("productId")), {})
                        cost = float(product.get("a", 0) or 0)
                        line["costUnit"] = cost
                        line["costTotal"] = cost * int(line.get("qty", 0) or 0)
            elif name == "movements":
                row = copy.deepcopy(row)
                if str(row.get("transactionId", "")) not in new_transaction_ids:
                    # A movement for an older or hidden transaction must be unchanged.
                    old = old_rows.get(key)
                    if old is None:
                        raise HTTPException(status_code=403, detail="Mouvement de stock non autorisé pour ce rôle.")
                if member.role == "cashier":
                    tx = next((item for item in result.get("transactions", []) if str(item.get("id")) == str(row.get("transactionId"))), None)
                    if tx:
                        line = next((item for item in tx.get("lines", []) if str(item.get("productId")) == str(row.get("productId"))), None)
                        if line:
                            row["costUnit"] = line.get("costUnit", 0)
            elif name == "sa" and member.role == "cashier":
                row = copy.deepcopy(row)
                product = old_products.get(str(row.get("productId")), {})
                cost = float(product.get("a", 0) or 0)
                row["costUnit"] = cost
                row["costTotal"] = cost * int(row.get("q", 0) or 0)
            combined.append(row)
        result[name] = combined

    # Keep all server-only collections and store settings. They are never replaced
    # by the reduced snapshot sent by a cashier or stock manager.
    result["s"] = copy.deepcopy(previous.get("s", {}))
    return result


def _merge_concurrent_snapshot(previous, incoming, member):
    """Rebase new immutable business events from a stale device onto the latest store state."""
    if not isinstance(incoming, dict):
        raise HTTPException(status_code=422, detail="Instantané local invalide.")

    if _is_admin(member):
        result = copy.deepcopy(previous)
        old_products = _by_id(previous.get("p", []))
        incoming_products = _by_id(incoming.get("p", []))
        products = [copy.deepcopy(row) for row in previous.get("p", []) if isinstance(row, dict)]

        # Preserve products created by another device after this device's base
        # revision. A stale client may not remove or overwrite concurrent edits.
        for product_id, incoming_product in incoming_products.items():
            current_product = old_products.get(product_id)
            if current_product is None:
                products.append(copy.deepcopy(incoming_product))
                continue
            current_catalog = copy.deepcopy(current_product)
            incoming_catalog = copy.deepcopy(incoming_product)
            current_catalog.pop("q", None)
            incoming_catalog.pop("q", None)
            if incoming_catalog != current_catalog:
                raise HTTPException(
                    status_code=409,
                    detail="Le catalogue a changé sur un autre appareil. Actualisez avant de modifier cet article."
                )
        if incoming.get("s", {}) != previous.get("s", {}):
            raise HTTPException(
                status_code=409,
                detail="Les paramètres de la boutique ont changé sur un autre appareil. Actualisez avant de les modifier."
            )
        result["p"] = products

        # Merge immutable, ID-addressed records by addition. Existing rows are
        # never replaced; edits to mutable records must be retried on a fresh pull.
        collections = (
            "transactions", "movements", "sa", "pu", "db", "ch", "rh", "ds",
            "priceHistory", "returns", "losses"
        )
        for name in collections:
            old_rows = _by_id(previous.get(name, []))
            incoming_rows = _by_id(incoming.get(name, []))
            combined = [copy.deepcopy(row) for row in previous.get(name, []) if isinstance(row, dict)]
            for key, row in incoming_rows.items():
                if key in old_rows:
                    if row != old_rows[key]:
                        raise HTTPException(
                            status_code=409,
                            detail="Une donnée existante a été modifiée sur un autre appareil : " + name + "."
                        )
                    continue
                combined.append(copy.deepcopy(row))
            result[name] = combined
    else:
        # Keep the role projection (and its permission checks), but restore the
        # latest canonical stock before adding the unseen transactions below.
        result = _merge_role_snapshot(previous, incoming, member)

    previous_transactions = _by_id(previous.get("transactions", []))
    incoming_transactions = _by_id(incoming.get("transactions", []))
    deltas = {}
    for transaction_id, transaction in incoming_transactions.items():
        if transaction_id in previous_transactions:
            continue
        for line in transaction.get("lines") or []:
            product_id = str(line.get("productId", ""))
            if product_id:
                deltas[product_id] = deltas.get(product_id, 0) + int(line.get("delta", 0) or 0)

    canonical_products = _by_id(result.get("p", []))
    for product_id, product in canonical_products.items():
        current = old_products.get(product_id) if _is_admin(member) else _by_id(previous.get("p", [])).get(product_id)
        if current is None:
            continue
        product["q"] = int(current.get("q", 0) or 0) + deltas.get(product_id, 0)

    # Keep the original product ordering while applying the computed quantities.
    quantities = {key: row.get("q", 0) for key, row in canonical_products.items()}
    result["p"] = [
        {**row, "q": quantities.get(str(row.get("id")), row.get("q", 0))}
        for row in result.get("p", []) if isinstance(row, dict)
    ]
    return result


def _by_id(rows):
    result = {}
    for row in rows or []:
        if isinstance(row, dict) and row.get("id") is not None:
            key = str(row["id"])
            if key in result and result[key] != row:
                raise HTTPException(status_code=409, detail="Identifiant dupliqué dans une collection.")
            result[key] = row
    return result


def _validate_transition(previous, incoming, member, store_id, device_id, db):
    old_products = {str(p["id"]): p for p in previous.get("p", []) if isinstance(p, dict) and p.get("id") is not None}
    new_products = {str(p["id"]): p for p in incoming.get("p", []) if isinstance(p, dict) and p.get("id") is not None}
    if len(new_products) != len(incoming.get("p", [])):
        raise HTTPException(status_code=422, detail="Chaque article doit posséder un identifiant unique.")

    old_tx = _by_id(previous.get("transactions", []))
    new_tx = _by_id(incoming.get("transactions", []))
    old_moves = _by_id(previous.get("movements", []))
    new_moves = _by_id(incoming.get("movements", []))
    for key, row in old_tx.items():
        if new_tx.get(key) != row:
            raise HTTPException(status_code=409, detail="Une transaction synchronisée a été supprimée ou modifiée.")
    for key, row in old_moves.items():
        if new_moves.get(key) != row:
            raise HTTPException(status_code=409, detail="Un mouvement de stock synchronisé a été supprimé ou modifié.")

    if _is_admin(member):
        if set(old_products) - set(new_products):
            raise HTTPException(status_code=409, detail="Un article synchronisé ne peut pas être supprimé ; archivez-le.")
    else:
        if set(old_products) - set(new_products) or set(new_products) - set(old_products):
            raise HTTPException(status_code=403, detail="Seul l'administrateur peut créer ou retirer un article.")
        protected = ("n", "a", "v", "t", "barcode", "active")
        for key, old in old_products.items():
            if any(old.get(field) != new_products[key].get(field) for field in protected):
                raise HTTPException(status_code=403, detail="La modification du catalogue est réservée à l'administrateur.")

    new_transactions = [row for key, row in new_tx.items() if key not in old_tx]
    expected_delta = {}
    for transaction in new_transactions:
        kind = str(transaction.get("type", ""))
        lines = transaction.get("lines") or []
        if not isinstance(lines, list):
            raise HTTPException(status_code=422, detail="Lignes de transaction invalides.")
        if kind in ("purchase", "return", "loss", "opening", "adjustment") and not _can_manage_stock(member):
            raise HTTPException(status_code=403, detail="Les achats et ajustements de stock sont réservés à l'administrateur.")
        if kind not in ("sale", "purchase", "return", "loss", "opening", "adjustment", "receipt", "debt_payment", "debt_issue"):
            raise HTTPException(status_code=422, detail="Type de transaction inconnu : " + kind)
        for line in lines:
            product_id = str(line.get("productId", ""))
            if not product_id:
                raise HTTPException(status_code=422, detail="Une ligne de transaction n'a pas d'article.")
            product = new_products.get(product_id)
            if product is None:
                raise HTTPException(status_code=422, detail="Une transaction référence un article absent du catalogue.")
            if kind == "sale" and product.get("active") is False:
                raise HTTPException(status_code=409, detail="La vente référence un article archivé.")
            try:
                quantity, delta = int(line.get("qty")), int(line.get("delta", 0))
            except (TypeError, ValueError):
                raise HTTPException(status_code=422, detail="Quantité ou mouvement invalide.")
            if quantity <= 0:
                raise HTTPException(status_code=422, detail="La quantité doit être positive.")
            expected = {"sale": -quantity, "purchase": quantity, "return": quantity, "loss": -quantity, "opening": quantity}.get(kind)
            if expected is not None and delta != expected:
                raise HTTPException(status_code=422, detail="Le mouvement ne correspond pas au type de transaction.")
            expected_delta[product_id] = expected_delta.get(product_id, 0) + delta
            if kind in ("sale", "purchase") and float(line.get("unitPrice") or 0) <= 0:
                raise HTTPException(status_code=422, detail="Le prix unitaire doit être positif.")

    # Chaque mouvement entrant/sortant doit correspondre exactement à une
    # ligne de transaction (y compris les transactions avec plusieurs lignes du même article).
    old_movement_ids = set(old_moves)
    new_movement_rows = [row for key, row in new_moves.items() if key not in old_movement_ids]
    movements_by_tx = {}
    for movement in new_movement_rows:
        tx_id = str(movement.get("transactionId", ""))
        movements_by_tx.setdefault(tx_id, []).append(movement)
    for transaction in new_transactions:
        if transaction.get("type") not in ("sale", "purchase", "return", "loss", "opening", "adjustment"):
            continue
        tx_id = str(transaction.get("id"))
        expected_lines = transaction.get("lines") or []
        actual = movements_by_tx.get(tx_id, [])
        expected_signature = sorted(
            (str(line.get("productId")), int(line.get("qty", 0)), int(line.get("delta", 0)))
            for line in expected_lines
        )
        actual_signature = sorted(
            (str(row.get("productId")), int(row.get("qty", 0)), int(row.get("delta", 0)))
            for row in actual
        )
        if actual_signature != expected_signature:
            raise HTTPException(status_code=422, detail="Le journal des mouvements ne correspond pas aux lignes de transaction.")

    # Les historiques de vente pré-étape 4 peuvent exister dans "sa" sans
    # transaction liée. On les inclut pour ne pas refuser un retour légitime.
    products_by_name = {
        str(product.get("n", "")).casefold(): str(product_id)
        for product_id, product in new_products.items()
    }
    sold = {}
    returned = {}
    sale_transaction_ids = set()
    for sale in incoming.get("sa", []):
        pid = str(sale.get("productId") or products_by_name.get(str(sale.get("n", "")).casefold(), ""))
        if pid:
            sold[pid] = sold.get(pid, 0) + int(sale.get("q", 0) or 0)
        if sale.get("transactionId"):
            sale_transaction_ids.add(str(sale["transactionId"]))
    for transaction in new_tx.values():
        if transaction.get("type") != "sale" or str(transaction.get("id")) in sale_transaction_ids:
            continue
        for line in transaction.get("lines") or []:
            pid = str(line.get("productId"))
            sold[pid] = sold.get(pid, 0) + int(line.get("qty", 0) or 0)
    return_rows = incoming.get("returns") or []
    if return_rows:
        for row in return_rows:
            pid = str(row.get("productId") or products_by_name.get(str(row.get("n", "")).casefold(), ""))
            if pid:
                returned[pid] = returned.get(pid, 0) + int(row.get("q", 0) or 0)
    else:
        for transaction in new_tx.values():
            if transaction.get("type") == "return":
                for line in transaction.get("lines") or []:
                    pid = str(line.get("productId"))
                    returned[pid] = returned.get(pid, 0) + int(line.get("qty", 0) or 0)
    for pid, quantity in returned.items():
        if quantity > sold.get(pid, 0):
            raise HTTPException(status_code=409, detail=f"Quantité retournée supérieure aux ventes enregistrées pour l'article {pid}.")
    for product_id in set(old_products) | set(new_products):
        old_qty = int(old_products.get(product_id, {}).get("q", 0) or 0)
        new_qty = int(new_products.get(product_id, {}).get("q", 0) or 0)
        if product_id not in old_products:
            # La création d'un article par l'administrateur peut définir son
            # stock initial. Les variations ultérieures, elles, exigent un
            # mouvement et une transaction journalisés.
            if not _is_admin(member):
                raise HTTPException(status_code=403, detail="Seul l'administrateur peut créer un article.")
            if expected_delta.get(product_id, 0) != 0:
                raise HTTPException(status_code=409, detail="Crée l'article et son stock initial avant d'enregistrer une vente ou un mouvement.")
            if new_qty < 0:
                raise HTTPException(status_code=409, detail="Le stock initial ne peut pas être négatif.")
            continue
        if new_qty - old_qty != expected_delta.get(product_id, 0):
            raise HTTPException(status_code=409, detail=f"Conflit de stock pour l'article {product_id} : le stock ne correspond pas aux mouvements.")
        if new_qty < 0:
            raise HTTPException(status_code=409, detail="Le stock ne peut pas devenir négatif.")

    for name in ("sa", "pu", "rh", "ds"):
        old_rows, new_rows = _by_id(previous.get(name, [])), _by_id(incoming.get(name, []))
        for key, row in old_rows.items():
            if new_rows.get(key) != row:
                raise HTTPException(status_code=409, detail="L'historique " + name + " a été modifié ou supprimé.")
    return new_transactions, []


def _daily_backup(db, store_id, revision, raw, checksum, actor):
    day = datetime.utcnow().date().isoformat()
    existing = db.query(ManageInkSyncBackup).filter_by(store_id=store_id, backup_date=day).first()
    if existing:
        # La sauvegarde quotidienne conserve le dernier état validé de la journée.
        existing.revision = revision
        existing.payload_json = _encrypt_text(raw)
        existing.checksum = checksum
        existing.created_by_crypt_id = actor
        existing.created_at = datetime.utcnow()
    else:
        db.add(ManageInkSyncBackup(
            store_id=store_id, revision=revision, backup_date=day,
            payload_json=_encrypt_text(raw), checksum=checksum, created_by_crypt_id=actor
        ))
    cutoff = (datetime.utcnow() - timedelta(days=SYNC_BACKUP_RETENTION_DAYS)).date().isoformat()
    db.query(ManageInkSyncBackup).filter(
        ManageInkSyncBackup.store_id == store_id, ManageInkSyncBackup.backup_date < cutoff
    ).delete(synchronize_session=False)


@app.post("/api/sync/device")
def sync_device(data: SyncDeviceRegister, identity: dict = Depends(current_crypt_identity), db: Session = Depends(get_db)):
    _store, member = _member(db, data.store_id, identity)
    try:
        uuid.UUID(data.device_id)
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(status_code=422, detail="Identifiant d'appareil invalide.")
    row = db.query(ManageInkSyncDevice).filter_by(store_id=data.store_id, device_id=data.device_id).first()
    if row:
        if row.crypt_id != identity["crypt_id"] or row.revoked_at:
            raise HTTPException(status_code=403, detail="Cet appareil est déjà utilisé ou révoqué.")
        row.device_name, row.last_seen_at = data.device_name.strip() or "Appareil", datetime.utcnow()
        if not row.approved_at:
            row.approved_at = datetime.utcnow()
    else:
        # L'appareil est lié à une identité CRYPT déjà membre actif de la boutique.
        row = ManageInkSyncDevice(
            store_id=data.store_id, device_id=data.device_id, crypt_id=identity["crypt_id"],
            device_name=data.device_name.strip() or "Appareil",
            approved_at=datetime.utcnow()
        )
        db.add(row)
    db.commit()
    return {
        "ok": True, "device_id": row.device_id, "role": member.role,
        "status": "approved" if row.approved_at else "pending"
    }


@app.get("/api/sync/devices")
def sync_list_devices(store_id: str, identity: dict = Depends(current_crypt_identity), db: Session = Depends(get_db)):
    _store, member = _member(db, store_id, identity)
    if member.role not in ("owner", "admin", "manager_stock"):
        raise HTTPException(status_code=403, detail="La liste des caisses est réservée à l'administrateur et au gestionnaire de stock.")
    rows = db.query(ManageInkSyncDevice).filter_by(store_id=store_id, revoked_at=None).order_by(
        ManageInkSyncDevice.last_seen_at.desc()
    ).all()
    members = {
        row.crypt_id: row for row in db.query(ManageInkStoreMember).filter_by(store_id=store_id, status="active").all()
    }
    return {"devices": [{
        "device_id": row.device_id,
        "device_name": row.device_name,
        "member_name": members[row.crypt_id].full_name if row.crypt_id in members else "Membre inactif",
        "role": members[row.crypt_id].role if row.crypt_id in members else "inactive",
        "status": "approved" if row.approved_at else "pending",
        "last_seen_at": row.last_seen_at.isoformat() if row.last_seen_at else None
    } for row in rows if row.crypt_id in members]}


@app.post("/api/sync/devices/approve")
def sync_approve_device(data: SyncDeviceApprove, identity: dict = Depends(current_crypt_identity), db: Session = Depends(get_db)):
    _store, member = _member(db, data.store_id, identity)
    if not _is_admin(member):
        raise HTTPException(status_code=403, detail="Seul l'administrateur peut autoriser un nouvel appareil.")
    _device(db, data.store_id, data.actor_device_id, identity)
    try:
        uuid.UUID(data.target_device_id)
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(status_code=422, detail="Identifiant de l'appareil cible invalide.")
    target = db.query(ManageInkSyncDevice).filter_by(
        store_id=data.store_id, device_id=data.target_device_id, revoked_at=None
    ).with_for_update().first()
    if not target:
        raise HTTPException(status_code=404, detail="Appareil introuvable ou révoqué.")
    if target.approved_at:
        return {"ok": True, "already_approved": True, "device_id": target.device_id}
    target.approved_at = datetime.utcnow()
    db.commit()
    return {"ok": True, "device_id": target.device_id, "status": "approved"}


@app.post("/api/sync/devices/revoke")
def sync_revoke_device(data: SyncDeviceRevoke, identity: dict = Depends(current_crypt_identity), db: Session = Depends(get_db)):
    _store, member = _member(db, data.store_id, identity)
    if not _is_admin(member):
        raise HTTPException(status_code=403, detail="Seul l'administrateur peut révoquer un appareil.")
    _device(db, data.store_id, data.actor_device_id, identity)
    try:
        uuid.UUID(data.target_device_id)
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(status_code=422, detail="Identifiant de l'appareil cible invalide.")
    if data.target_device_id == data.actor_device_id:
        raise HTTPException(status_code=409, detail="Utilisez une autre session administrateur pour révoquer cet appareil.")
    target = db.query(ManageInkSyncDevice).filter_by(
        store_id=data.store_id, device_id=data.target_device_id
    ).with_for_update().first()
    if not target:
        raise HTTPException(status_code=404, detail="Appareil introuvable dans cette boutique.")
    if target.revoked_at:
        return {"ok": True, "already_revoked": True, "device_id": target.device_id}
    target.revoked_at = datetime.utcnow()
    leases = db.query(ManageInkStockLease).filter_by(
        store_id=data.store_id, device_id=data.target_device_id, status="active"
    ).with_for_update().all()
    released = 0
    for lease in leases:
        released += int(lease.remaining_qty or 0)
        lease.remaining_qty = 0
        lease.status = "revoked"
        lease.updated_at = datetime.utcnow()
    db.commit()
    return {
        "ok": True, "device_id": target.device_id,
        "released_reserved_units": released
    }


@app.post("/api/sync/push")
def sync_push(data: SyncPushRequest, identity: dict = Depends(current_crypt_identity), db: Session = Depends(get_db)):
    _store, member = _member(db, data.store_id, identity)
    device = _device(db, data.store_id, data.device_id, identity)
    if len(data.operations) > SYNC_BATCH_LIMIT:
        raise HTTPException(status_code=413, detail=f"Maximum {SYNC_BATCH_LIMIT} opérations par lot.")
    results = []
    for operation in data.operations:
        try:
            uuid.UUID(operation.operation_id)
        except (ValueError, TypeError, AttributeError):
            results.append({"operation_id": operation.operation_id, "status": "rejected", "code": "invalid_id"})
            break
        if operation.operation_type not in ("bootstrap", "snapshot"):
            results.append({"operation_id": operation.operation_id, "status": "rejected", "code": "invalid_type"})
            break
        try:
            request_raw = _snapshot_json(operation.snapshot)
            request_checksum = _checksum(request_raw)
            existing = db.query(ManageInkSyncEvent).filter_by(store_id=data.store_id, event_id=operation.operation_id).first()
            if existing:
                if existing.checksum != request_checksum:
                    results.append({
                        "operation_id": operation.operation_id, "status": "conflict",
                        "code": "idempotency_key_reused",
                        "message": "Cet identifiant d'opération a déjà été accepté avec un contenu différent."
                    })
                    break
                results.append({"operation_id": operation.operation_id, "status": "duplicate", "revision": existing.revision})
                continue
            if db.bind.dialect.name == "postgresql":
                db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:key))"), {"key": data.store_id})
            # Recheck l'identifiant après le verrou : deux tentatives parallèles
            # du même événement retournent le même accusé sans créer de révision.
            existing = db.query(ManageInkSyncEvent).filter_by(
                store_id=data.store_id, event_id=operation.operation_id
            ).first()
            if existing:
                db.rollback()
                if existing.checksum != request_checksum:
                    results.append({
                        "operation_id": operation.operation_id, "status": "conflict",
                        "code": "idempotency_key_reused",
                        "message": "Cet identifiant d'opération a déjà été accepté avec un contenu différent."
                    })
                    break
                results.append({"operation_id": operation.operation_id, "status": "duplicate", "revision": existing.revision})
                continue
            state = db.query(ManageInkSyncState).filter_by(store_id=data.store_id).with_for_update().first()
            new_transactions = []
            if state is None:
                if operation.operation_type != "bootstrap" or operation.base_revision != 0 or not _is_admin(member):
                    raise HTTPException(status_code=409, detail="Seul l'administrateur peut initialiser la synchronisation à la révision zéro.")
                canonical_snapshot = operation.snapshot
                raw = _snapshot_json(canonical_snapshot)
                checksum = _checksum(raw)
                revision = 1
                state = ManageInkSyncState(store_id=data.store_id, revision=revision, payload_json=_encrypt_text(raw), checksum=checksum, updated_at=datetime.utcnow())
                db.add(state)
            else:
                if operation.operation_type == "bootstrap":
                    raise HTTPException(status_code=409, detail="La synchronisation de cette boutique est déjà initialisée.")
                if operation.base_revision > state.revision:
                    results.append({"operation_id": operation.operation_id, "status": "conflict", "code": "revision_conflict", "current_revision": state.revision, "message": "La révision de l'appareil est plus récente que celle du serveur. Actualisez la synchronisation."})
                    db.rollback()
                    break
                previous_snapshot = json.loads(_decrypt_text(state.payload_json))
                if operation.base_revision < state.revision:
                    current_transaction_ids = set(_by_id(previous_snapshot.get("transactions", [])).keys())
                    incoming_transaction_ids = set(_by_id(operation.snapshot.get("transactions", [])).keys())
                    # A stale snapshot that contains no new transaction is not
                    # safe to replay as a stock change. Keep the normal conflict
                    # path for settings/catalogue edits and old snapshots.
                    if not (incoming_transaction_ids - current_transaction_ids):
                        results.append({"operation_id": operation.operation_id, "status": "conflict", "code": "revision_conflict", "current_revision": state.revision, "message": "Une autre caisse a synchronisé avant cet appareil. Actualisez avant de réessayer."})
                        db.rollback()
                        break
                    canonical_snapshot = _merge_concurrent_snapshot(previous_snapshot, operation.snapshot, member)
                else:
                    canonical_snapshot = _merge_role_snapshot(previous_snapshot, operation.snapshot, member)
                new_transactions, _unused = _validate_transition(
                    previous_snapshot, canonical_snapshot, member, data.store_id, data.device_id, db
                )
                raw = _snapshot_json(canonical_snapshot)
                checksum = _checksum(raw)
                revision = state.revision + 1
                state.revision, state.payload_json, state.checksum = revision, _encrypt_text(raw), checksum
                state.updated_at = datetime.utcnow()

            summary = {
                "operation_id": operation.operation_id,
                "operation_type": operation.operation_type,
                "new_transaction_ids": [str(row.get("id")) for row in new_transactions if row.get("id") is not None],
                "checksum": checksum
            }
            db.add(ManageInkSyncEvent(
                store_id=data.store_id, event_id=operation.operation_id, device_id=data.device_id,
                revision=revision, base_revision=operation.base_revision, event_type=operation.operation_type,
                payload_json=_encrypt_text(_json(summary)), checksum=request_checksum, actor_crypt_id=identity["crypt_id"]
            ))
            db.flush()
            _daily_backup(db, data.store_id, revision, raw, checksum, identity["crypt_id"])
            device.last_seen_at = datetime.utcnow()
            db.commit()
            results.append({"operation_id": operation.operation_id, "status": "accepted", "revision": revision})
        except HTTPException as exc:
            db.rollback()
            results.append({
                "operation_id": operation.operation_id,
                "status": "conflict" if exc.status_code == 409 else "rejected",
                "code": "conflict" if exc.status_code == 409 else "validation_error",
                "message": exc.detail
            })
            break
        except Exception as exc:
            db.rollback()
            print(f"ManageInk sync push: {type(exc).__name__}", flush=True)
            results.append({"operation_id": operation.operation_id, "status": "retry", "code": "server_error", "message": "Opération non confirmée. Réessayez sans supprimer l'outbox."})
            break
    current = db.query(ManageInkSyncState).filter_by(store_id=data.store_id).first()
    return {"store_id": data.store_id, "revision": current.revision if current else 0, "results": results}


@app.get("/api/sync/pull")
def sync_pull(store_id: str, device_id: str, cursor: int = 0, identity: dict = Depends(current_crypt_identity), db: Session = Depends(get_db)):
    _store, member = _member(db, store_id, identity)
    device = _device(db, store_id, device_id, identity)
    state = db.query(ManageInkSyncState).filter_by(store_id=store_id).first()
    if not state:
        db.commit()
        return {"store_id": store_id, "initialized": False, "revision": 0, "cursor": 0, "snapshot": None, "events": []}
    events = db.query(ManageInkSyncEvent).filter(
        ManageInkSyncEvent.store_id == store_id, ManageInkSyncEvent.revision > max(0, cursor)
    ).order_by(ManageInkSyncEvent.revision.asc()).limit(100).all()
    device.last_seen_at = datetime.utcnow()
    full_snapshot = json.loads(_decrypt_text(state.payload_json))
    role_snapshot = _project_snapshot_for_member(full_snapshot, member)
    role_checksum = _checksum(role_snapshot)
    db.commit()
    return {
        "store_id": store_id, "initialized": True, "revision": state.revision,
        "cursor": state.revision, "checksum": role_checksum, "role": member.role, "snapshot": role_snapshot,
        "events": [{
            "event_id": event.event_id, "revision": event.revision, "device_id": event.device_id,
            "type": event.event_type, "checksum": event.checksum,
            "created_at": event.created_at.isoformat() if event.created_at else None
        } for event in events]
    }


@app.get("/api/sync/leases")
def sync_list_leases(store_id: str, device_id: str, identity: dict = Depends(current_crypt_identity), db: Session = Depends(get_db)):
    _store, _member_row = _member(db, store_id, identity)
    _device(db, store_id, device_id, identity)
    state = db.query(ManageInkSyncState).filter_by(store_id=store_id).first()
    if not state:
        return {"initialized": False, "leases": [], "available": []}
    products = json.loads(_decrypt_text(state.payload_json)).get("p", [])
    rows = db.query(ManageInkStockLease).filter(
        ManageInkStockLease.store_id == store_id, ManageInkStockLease.status == "active",
        ManageInkStockLease.remaining_qty > 0
    ).all()
    reserved, own = {}, []
    for row in rows:
        key = str(row.product_id)
        reserved[key] = reserved.get(key, 0) + row.remaining_qty
        if row.device_id == device_id:
            own.append(row)
    available = []
    for product in products:
        key = str(product.get("id"))
        stock = int(product.get("q", 0) or 0)
        available.append({
            "product_id": key, "name": product.get("n", ""), "stock_server": stock,
            "reserved_total": reserved.get(key, 0), "available": max(0, stock - reserved.get(key, 0))
        })
    return {
        "initialized": True, "revision": state.revision,
        "leases": [{
            "id": row.id, "product_id": row.product_id, "allocated_qty": row.allocated_qty,
            "remaining_qty": row.remaining_qty, "status": row.status,
            "created_at": row.created_at.isoformat() if row.created_at else None
        } for row in own],
        "available": available
    }


@app.post("/api/sync/leases/allocate", status_code=201)
def sync_allocate_leases(data: SyncLeaseAllocate, identity: dict = Depends(current_crypt_identity), db: Session = Depends(get_db)):
    _store, member = _member(db, data.store_id, identity)
    _device(db, data.store_id, data.device_id, identity)
    if member.role not in ("owner", "admin", "manager_stock"):
        raise HTTPException(status_code=403, detail="Seul l'administrateur ou le gestionnaire de stock peut attribuer les quotas.")
    target_device_id = data.target_device_id or data.device_id
    try:
        uuid.UUID(target_device_id)
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(status_code=422, detail="Identifiant de la caisse destinataire invalide.")
    target_device = db.query(ManageInkSyncDevice).filter_by(
        store_id=data.store_id, device_id=target_device_id, revoked_at=None
    ).first()
    if not target_device:
        raise HTTPException(status_code=404, detail="La caisse destinataire n'est pas enregistrée ou a été révoquée.")
    try:
        uuid.UUID(data.request_id)
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(status_code=422, detail="Identifiant de demande de quota invalide.")
    if not data.items or len(data.items) > 100:
        raise HTTPException(status_code=422, detail="Demandez entre 1 et 100 quotas d'article.")
    if db.bind.dialect.name == "postgresql":
        db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:key))"), {"key": data.store_id})
    state = db.query(ManageInkSyncState).filter_by(store_id=data.store_id).with_for_update().first()
    if not state:
        raise HTTPException(status_code=409, detail="L'administrateur doit d'abord initialiser la synchronisation.")
    products = {str(p.get("id")): p for p in json.loads(_decrypt_text(state.payload_json)).get("p", []) if isinstance(p, dict)}
    requested = {}
    for item in data.items:
        key = str(item.product_id)
        requested[key] = requested.get(key, 0) + item.quantity
    existing = db.query(ManageInkStockLease).filter_by(store_id=data.store_id, request_id=data.request_id).all()
    if existing:
        if any(row.device_id != target_device_id for row in existing):
            raise HTTPException(status_code=409, detail="Cette demande de quota appartient à une autre caisse.")
        # Un même identifiant de demande doit toujours désigner exactement
        # les mêmes articles et quantités, même après consommation partielle.
        existing_request = {str(row.product_id): int(row.allocated_qty) for row in existing}
        if existing_request != requested:
            raise HTTPException(status_code=409, detail="Cet identifiant de demande a déjà été utilisé avec d'autres quantités.")
        return {"request_id": data.request_id, "idempotent_replay": True, "leases": [{
            "id": row.id, "product_id": row.product_id, "allocated_qty": row.allocated_qty,
            "remaining_qty": row.remaining_qty, "status": row.status
        } for row in existing]}
    reserved_rows = db.query(ManageInkStockLease).filter(
        ManageInkStockLease.store_id == data.store_id, ManageInkStockLease.status == "active",
        ManageInkStockLease.remaining_qty > 0
    ).with_for_update().all()
    reserved = {}
    for row in reserved_rows:
        key = str(row.product_id)
        reserved[key] = reserved.get(key, 0) + row.remaining_qty
    leases = []
    for product_id, quantity in requested.items():
        product = products.get(product_id)
        if not product:
            raise HTTPException(status_code=404, detail=f"Article {product_id} absent du stock serveur.")
        available = max(0, int(product.get("q", 0) or 0) - reserved.get(product_id, 0))
        if quantity > available:
            raise HTTPException(status_code=409, detail=f"Quota insuffisant pour {product.get('n', product_id)} : {available} unité(s) disponibles.")
        leases.append(ManageInkStockLease(
            id=str(uuid.uuid5(uuid.UUID(data.request_id), product_id)),
            store_id=data.store_id, device_id=target_device_id, product_id=product_id,
            request_id=data.request_id, allocated_qty=quantity, remaining_qty=quantity, status="active"
        ))
    db.add_all(leases)
    db.commit()
    return {"request_id": data.request_id, "idempotent_replay": False, "leases": [{
        "id": row.id, "product_id": row.product_id, "allocated_qty": row.allocated_qty,
        "remaining_qty": row.remaining_qty, "status": row.status
    } for row in leases]}


@app.post("/api/sync/leases/release")
def sync_release_leases(data: SyncLeaseRelease, identity: dict = Depends(current_crypt_identity), db: Session = Depends(get_db)):
    _store, _member_row = _member(db, data.store_id, identity)
    _device(db, data.store_id, data.device_id, identity)
    if not data.lease_ids or len(data.lease_ids) > 200:
        raise HTTPException(status_code=422, detail="Sélection de quotas invalide.")
    rows = db.query(ManageInkStockLease).filter(
        ManageInkStockLease.store_id == data.store_id, ManageInkStockLease.device_id == data.device_id,
        ManageInkStockLease.id.in_(data.lease_ids), ManageInkStockLease.status == "active"
    ).with_for_update().all()
    for row in rows:
        row.remaining_qty, row.status, row.updated_at = 0, "released", datetime.utcnow()
    db.commit()
    return {"released": len(rows)}


@app.get("/api/sync/backups")
def sync_list_backups(store_id: str, identity: dict = Depends(current_crypt_identity), db: Session = Depends(get_db)):
    _store, member = _member(db, store_id, identity)
    if not _is_admin(member):
        raise HTTPException(status_code=403, detail="Les sauvegardes serveur sont réservées à l'administrateur.")
    rows = db.query(ManageInkSyncBackup).filter_by(store_id=store_id).order_by(
        ManageInkSyncBackup.created_at.desc()
    ).limit(SYNC_BACKUP_RETENTION_DAYS).all()
    return {"backups": [{
        "id": row.id, "date": row.backup_date, "revision": row.revision,
        "checksum": row.checksum, "created_at": row.created_at.isoformat() if row.created_at else None
    } for row in rows]}


@app.get("/api/sync/backups/{backup_id}")
def sync_get_backup(backup_id: str, identity: dict = Depends(current_crypt_identity), db: Session = Depends(get_db)):
    row = db.query(ManageInkSyncBackup).filter_by(id=backup_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Sauvegarde introuvable.")
    _store, member = _member(db, row.store_id, identity)
    if not _is_admin(member):
        raise HTTPException(status_code=403, detail="Les sauvegardes serveur sont réservées à l'administrateur.")
    return {
        "id": row.id, "store_id": row.store_id, "date": row.backup_date,
        "revision": row.revision, "checksum": row.checksum,
        "snapshot": json.loads(_decrypt_text(row.payload_json))
    }




@app.get("/api/platform/console/overview")
def manageink_platform_console_overview(
    platform_key: str = Header(default="", alias="X-ManageInk-Platform-Key"),
    db: Session = Depends(get_db),
):
    """Anonymous cross-store business aggregates for the secured CRYPT Command Center."""
    expected = os.getenv("MANAGEINK_PLATFORM_SECRET", "").strip()
    if len(expected) < 32:
        raise HTTPException(status_code=503, detail="La connexion de supervision CRYPT n'est pas configurée.")
    if not platform_key or not hmac.compare_digest(platform_key, expected):
        raise HTTPException(status_code=403, detail="Accès de supervision refusé.")
    now = datetime.utcnow()
    stores = db.query(ManageInkStore).filter_by(is_active=1).all()
    store_ids = {row.id for row in stores}
    active_members = db.query(ManageInkStoreMember).filter(
        ManageInkStoreMember.store_id.in_(store_ids), ManageInkStoreMember.status == "active",
    ).all() if store_ids else []
    unique_users = len({row.crypt_id for row in active_members})
    devices_active = db.query(ManageInkSyncDevice).filter(
        ManageInkSyncDevice.store_id.in_(store_ids),
        ManageInkSyncDevice.revoked_at.is_(None),
        ManageInkSyncDevice.last_seen_at >= now - timedelta(minutes=5),
    ).count() if store_ids else 0
    states = db.query(ManageInkSyncState).filter(ManageInkSyncState.store_id.in_(store_ids)).all() if store_ids else []
    backups = db.query(ManageInkSyncBackup).filter(ManageInkSyncBackup.store_id.in_(store_ids)).all() if store_ids else []
    store_currency = {row.id: str(row.currency or "—").upper() for row in stores}
    products, product_records, invalid_snapshots = {}, 0, 0
    commerce = {}
    sales_count_total = purchase_count_total = open_debts_count_total = 0

    def currency_bucket(currency):
        return commerce.setdefault(currency, {
            "sales_count": 0, "sales_amount": 0.0,
            "purchase_count": 0, "purchase_amount": 0.0,
            "returns_count": 0, "returns_amount": 0.0,
            "open_debts_count": 0, "open_debt_amount": 0.0,
            "inventory_purchase_value": 0.0, "inventory_sale_value": 0.0,
            "products_count": 0, "last_transaction_at": None,
        })

    def numeric(value):
        try:
            result = float(value or 0)
            return result if result == result and result not in (float("inf"), float("-inf")) else 0.0
        except (TypeError, ValueError):
            return 0.0

    for state in states:
        try:
            snapshot = json.loads(_decrypt_text(state.payload_json))
        except Exception:
            invalid_snapshots += 1
            continue
        if not isinstance(snapshot, dict):
            invalid_snapshots += 1
            continue
        currency = store_currency.get(state.store_id, "—")
        bucket = currency_bucket(currency)
        products_in_snapshot = snapshot.get("p", [])
        if not isinstance(products_in_snapshot, list):
            products_in_snapshot = []
        for product in products_in_snapshot:
            if not isinstance(product, dict) or not str(product.get("n") or "").strip():
                continue
            product_records += 1
            name = str(product.get("n") or "").strip()
            key = (name.casefold(), currency)
            row = products.setdefault(key, {
                "name": name, "currency": currency, "shops_count": 0,
                "quantity_total": 0, "purchase_prices": [], "sale_prices": [],
                "low_stock_records": 0, "records": 0,
            })
            row["shops_count"] += 1
            row["quantity_total"] += max(0, int(product.get("q") or 0))
            row["records"] += 1
            try:
                value = float(product.get("a") or 0)
                if value > 0: row["purchase_prices"].append(value)
            except (TypeError, ValueError): pass
            try:
                value = float(product.get("v") or 0)
                if value > 0: row["sale_prices"].append(value)
            except (TypeError, ValueError): pass
            try:
                if int(product.get("q") or 0) <= int(product.get("t") or 0):
                    row["low_stock_records"] += 1
            except (TypeError, ValueError): pass

        # Commercial amounts remain separated by currency; CDF and USD are never added together.
        # The canonical transaction journal wins; legacy snapshots use sales/purchase histories.
        transactions = snapshot.get("transactions")
        if isinstance(transactions, list) and transactions:
            for transaction in transactions:
                if not isinstance(transaction, dict):
                    continue
                kind = str(transaction.get("type") or "").lower()
                amount = numeric(transaction.get("total"))
                if kind == "sale":
                    bucket["sales_count"] += 1
                    bucket["sales_amount"] += amount
                elif kind == "purchase":
                    bucket["purchase_count"] += 1
                    bucket["purchase_amount"] += amount
                elif kind == "return":
                    bucket["returns_count"] += 1
                    bucket["returns_amount"] += amount
                if kind in ("sale", "purchase", "return", "loss"):
                    at = str(transaction.get("at") or transaction.get("date") or "")
                    if at and (bucket["last_transaction_at"] is None or at > bucket["last_transaction_at"]):
                        bucket["last_transaction_at"] = at
        else:
            for name, count_key, amount_key in (
                ("sa", "sales_count", "sales_amount"),
                ("pu", "purchase_count", "purchase_amount"),
            ):
                history = snapshot.get(name, [])
                for item in history if isinstance(history, list) else []:
                    if not isinstance(item, dict):
                        continue
                    bucket[count_key] += 1
                    bucket[amount_key] += numeric(item.get("t"))
                    at = str(item.get("d") or "")
                    if at and (bucket["last_transaction_at"] is None or at > bucket["last_transaction_at"]):
                        bucket["last_transaction_at"] = at

        for debt in snapshot.get("db", []) if isinstance(snapshot.get("db"), list) else []:
            if not isinstance(debt, dict):
                continue
            remaining = max(0.0, numeric(debt.get("m")))
            if remaining > 0:
                bucket["open_debts_count"] += 1
                bucket["open_debt_amount"] += remaining

        bucket["products_count"] += sum(
            1 for product in products_in_snapshot
            if isinstance(product, dict) and str(product.get("n") or "").strip()
        )
        for product in products_in_snapshot:
            if not isinstance(product, dict):
                continue
            quantity = max(0.0, numeric(product.get("q")))
            bucket["inventory_purchase_value"] += quantity * max(0.0, numeric(product.get("a")))
            bucket["inventory_sale_value"] += quantity * max(0.0, numeric(product.get("v")))

    product_rows = []
    for row in products.values():
        purchase, sale = row.pop("purchase_prices"), row.pop("sale_prices")
        row["purchase_price_min"] = min(purchase) if purchase else None
        row["purchase_price_max"] = max(purchase) if purchase else None
        row["purchase_price_average"] = round(sum(purchase) / len(purchase), 2) if purchase else None
        row["sale_price_min"] = min(sale) if sale else None
        row["sale_price_max"] = max(sale) if sale else None
        row["sale_price_average"] = round(sum(sale) / len(sale), 2) if sale else None
        product_rows.append(row)
    product_rows.sort(key=lambda row: (row["name"].casefold(), row["currency"]))
    latest_backup = max((row.created_at for row in backups if row.created_at), default=None)
    for bucket in commerce.values():
        for key in (
            "sales_amount", "purchase_amount", "returns_amount", "open_debt_amount",
            "inventory_purchase_value", "inventory_sale_value",
        ):
            bucket[key] = round(bucket[key], 2)
        sales_count_total += bucket["sales_count"]
        purchase_count_total += bucket["purchase_count"]
        open_debts_count_total += bucket["open_debts_count"]
    return {
        "status": "ok", "generated_at": now.isoformat() + "Z",
        "stores_active": len(stores), "unique_active_users": unique_users,
        "active_memberships": len(active_members), "devices_seen_last_5m": devices_active,
        "stores_with_server_sync": len(states), "stores_without_server_sync": max(0, len(stores)-len(states)),
        "product_records": product_records, "unique_products": len(product_rows),
        "low_stock_product_records": sum(row["low_stock_records"] for row in product_rows),
        "sales_count_total": sales_count_total,
        "purchase_count_total": purchase_count_total,
        "open_debts_count_total": open_debts_count_total,
        "commercial_by_currency": commerce,
        "server_snapshot_backups": len(backups),
        "latest_snapshot_backup_at": latest_backup.isoformat() + "Z" if latest_backup else None,
        "unreadable_snapshots": invalid_snapshots, "products": product_rows[:1000],
        "privacy": "Données agrégées : aucun identifiant de boutique, propriétaire ou employé n'est exposé.",
    }

@app.get("/api/sync/integrity")
def sync_integrity(store_id: str, identity: dict = Depends(current_crypt_identity), db: Session = Depends(get_db)):
    _store, member = _member(db, store_id, identity)
    if not _is_admin(member):
        raise HTTPException(status_code=403, detail="Le contrôle d'intégrité est réservé à l'administrateur.")
    issues = []
    state = db.query(ManageInkSyncState).filter_by(store_id=store_id).first()
    snapshot_report = {"initialized": bool(state), "valid": False, "revision": 0}
    if state:
        snapshot_report["revision"] = state.revision
        try:
            raw = _decrypt_text(state.payload_json)
            snapshot = json.loads(raw)
            snapshot_report["valid"] = _checksum(raw) == state.checksum
            snapshot_report["product_count"] = len(snapshot.get("p", []))
            snapshot_report["transaction_count"] = len(snapshot.get("transactions", []))
            snapshot_report["movement_count"] = len(snapshot.get("movements", []))
            if not snapshot_report["valid"]:
                issues.append("checksum_instantane_invalide")
            opening = snapshot.get("stockOpening")
            movements = snapshot.get("movements")
            if isinstance(opening, dict) and isinstance(movements, list):
                ledger_errors = []
                deltas = {}
                for movement in movements:
                    pid = str(movement.get("productId", ""))
                    if pid:
                        deltas[pid] = deltas.get(pid, 0) + int(movement.get("delta", 0) or 0)
                for product in snapshot.get("p", []):
                    pid = str(product.get("id"))
                    if pid not in opening:
                        ledger_errors.append(pid)
                        continue
                    expected = int(opening[pid]) + deltas.get(pid, 0)
                    actual = int(product.get("q", 0) or 0)
                    if expected != actual:
                        ledger_errors.append(pid)
                snapshot_report["stock_ledger_checked"] = True
                snapshot_report["stock_ledger_errors"] = ledger_errors
                if ledger_errors:
                    issues.append("journal_stock_incoherent")
            else:
                snapshot_report["stock_ledger_checked"] = False
        except Exception:
            issues.append("instantane_illisible_ou_non_dechiffrable")

    backups = db.query(ManageInkSyncBackup).filter_by(store_id=store_id).all()
    backup_errors = []
    for backup in backups:
        try:
            raw = _decrypt_text(backup.payload_json)
            json.loads(raw)
            if _checksum(raw) != backup.checksum:
                backup_errors.append(backup.id)
        except Exception:
            backup_errors.append(backup.id)
    if backup_errors:
        issues.append("sauvegardes_invalides")

    events = db.query(ManageInkSyncEvent).filter_by(store_id=store_id).all()
    event_errors = []
    for event in events:
        try:
            payload = json.loads(_decrypt_text(event.payload_json))
            if not isinstance(payload, dict):
                event_errors.append(event.id)
        except Exception:
            event_errors.append(event.id)
    if event_errors:
        issues.append("evenements_illisibles")

    schema_version = db.query(ManageInkSchemaMigration).order_by(ManageInkSchemaMigration.version.desc()).first()
    schema_ok = bool(schema_version and schema_version.version >= CURRENT_SCHEMA_VERSION)
    if not schema_ok:
        issues.append("version_schema_incomplete")

    return {
        "store_id": store_id,
        "status": "ok" if not issues and snapshot_report["initialized"] else ("uninitialized" if not snapshot_report["initialized"] else "warning"),
        "schema_version": schema_version.version if schema_version else 0,
        "schema_expected": CURRENT_SCHEMA_VERSION,
        "snapshot": snapshot_report,
        "backups": {"total": len(backups), "valid": len(backups) - len(backup_errors), "invalid_ids": backup_errors},
        "events": {"total": len(events), "decryptable": len(events) - len(event_errors), "invalid_ids": event_errors},
        "issues": issues
    }



@app.get("/api/platform/console/stores")
def manageink_platform_console_stores(
    platform_key: str = Header(default="", alias="X-ManageInk-Platform-Key"),
    query: str = "",
    limit: int = 100,
    offset: int = 0,
    db: Session = Depends(get_db),
):
    """Boutiques ManageInk pour le répertoire administrateur CRYPT.
    Expose uniquement les métadonnées de rattachement, jamais les coordonnées
    privées, les stocks, transactions ou données commerciales des boutiques.
    """
    expected = os.getenv("MANAGEINK_PLATFORM_SECRET", "").strip()
    if len(expected) < 32:
        raise HTTPException(status_code=503, detail="La connexion de supervision CRYPT n'est pas configurée.")
    if not platform_key or not hmac.compare_digest(platform_key, expected):
        raise HTTPException(status_code=403, detail="Accès de supervision refusé.")

    limit = max(1, min(int(limit or 100), 200))
    offset = max(0, min(int(offset or 0), 100000))
    statement = db.query(ManageInkStore).order_by(
        ManageInkStore.created_at.desc(), ManageInkStore.id.asc()
    )
    term = str(query or "").strip()
    if term:
        if len(term) < 2:
            raise HTTPException(status_code=422, detail="Saisis au moins 2 caractères pour rechercher.")
        pattern = "%" + term.replace("%", "\\%").replace("_", "\\_") + "%"
        statement = statement.filter(or_(
            ManageInkStore.name.ilike(pattern, escape="\\"),
            ManageInkStore.id.ilike(pattern, escape="\\"),
            ManageInkStore.owner_crypt_id.ilike(pattern, escape="\\"),
        ))

    rows = statement.offset(offset).limit(limit + 1).all()
    has_more = len(rows) > limit
    rows = rows[:limit]
    ids = [row.id for row in rows]
    member_counts = {}
    members_by_store = {}
    if ids:
        member_rows = db.query(ManageInkStoreMember).filter(
            ManageInkStoreMember.store_id.in_(ids),
        ).order_by(
            ManageInkStoreMember.store_id.asc(),
            ManageInkStoreMember.role.asc(),
            ManageInkStoreMember.crypt_id.asc(),
        ).all()
        for member in member_rows:
            members_by_store.setdefault(member.store_id, []).append({
                "crypt_id": member.crypt_id,
                "role": member.role,
                "status": member.status,
            })
            if member.status == "active":
                member_counts[member.store_id] = member_counts.get(member.store_id, 0) + 1

    return {
        "status": "ok",
        "generated_at": datetime.utcnow().isoformat() + "Z",
        "stores": [{
            "store_id": row.id,
            "name": row.name,
            "owner_crypt_id": row.owner_crypt_id,
            "currency": str(row.currency or "CDF").upper(),
            "is_active": bool(row.is_active),
            "active_members": member_counts.get(row.id, 0),
            "members": members_by_store.get(row.id, []),
            "created_at": row.created_at.isoformat() + "Z" if row.created_at else None,
        } for row in rows],
        "pagination": {
            "limit": limit,
            "offset": offset,
            "has_more": has_more,
            "next_offset": offset + len(rows) if has_more else None,
        },
    }
