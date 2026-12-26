"""Operator-only hard reset of a positively marked demo tenant."""
from __future__ import annotations

from graphlib import CycleError, TopologicalSorter
from pathlib import Path
import shutil
from uuid import UUID, uuid4

import boto3
from fastapi import HTTPException
from sqlalchemy import select, text

from src.app.config import settings
from src.app.database import SessionLocal
from src.app.tenancy.classification import CITYCHURCH_ID, SHARED_TABLES, TENANT_TABLES, TENANT_QUALIFIED
from src.app.tenancy.context import TenantContext, tenant_context
from src.app.tenancy.demo_lock import demo_lock_key
from src.app.tenancy.models import Tenant
from src.app.tenancy.provisioning import issue_token
from src.app.tenancy.session import bind_control_session, bind_setup_session
from src.app.tenancy.slugs import normalize_slug


def _lock(db, tenant_id):
    if db.get_bind().dialect.name != "postgresql":
        raise HTTPException(503, "Hard reset requires PostgreSQL")
    if not db.scalar(text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": demo_lock_key(tenant_id)}):
        raise HTTPException(409, "Demo workspace is busy; retry shortly")


def _target(db, slug, expected_id):
    row = db.scalar(select(Tenant).where(Tenant.slug == slug).with_for_update())
    if row is None or row.id != expected_id:
        raise HTTPException(409, "Workspace has changed; inspect again")
    if str(row.id) == CITYCHURCH_ID or not row.is_demo or row.status not in {"active", "pending_setup", "suspended"}:
        raise HTTPException(409, "Only marked demo workspaces can be reset")
    return row


def _catalogue_order(db):
    expected = {("public", t) for t in TENANT_TABLES if t != "song_lyric_index"}
    # Some installations have a legacy public lyric index as well as the
    # canonical schema version. Include both when present.
    qualified = {tuple(t.split(".", 1)) for t in TENANT_QUALIFIED}
    present = set()
    for schema, name, rls, forced in db.execute(text(
        "SELECT n.nspname,c.relname,c.relrowsecurity,c.relforcerowsecurity "
        "FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
        "WHERE n.nspname IN ('public','flocki_lyrics') AND c.relkind IN ('r','p')"
    )):
        key = (schema,name)
        if schema == "public" and name in SHARED_TABLES:
            continue
        if key not in expected | qualified | {("public","song_lyric_index")} or not rls or not forced:
            raise RuntimeError("Unclassified or unprotected table prevents demo reset")
        present.add(key)
    if not expected <= present or not any(t in present for t in qualified | {("public","song_lyric_index")}):
        raise RuntimeError("Incomplete tenant catalogue prevents demo reset")
    edges = {t:set() for t in present}
    linked = set()
    registry = ("public","tenants")
    credentials = ("public","tenant_provisioning_credentials")
    integrations = ("public","telegram_integrations")
    trello_boards = ("public","trello_board_registry")
    trello_hooks = ("public","trello_webhook_registrations")
    rows = db.execute(text("""
        SELECT ns.nspname, c.relname, rs.nspname, r.relname,
        ARRAY(SELECT att.attname FROM unnest(f.conkey) WITH ORDINALITY v(n,i)
          JOIN pg_attribute att ON att.attrelid=f.conrelid AND att.attnum=v.n ORDER BY v.i),
        ARRAY(SELECT att.attname FROM unnest(f.confkey) WITH ORDINALITY v(n,i)
          JOIN pg_attribute att ON att.attrelid=f.confrelid AND att.attnum=v.n ORDER BY v.i)
        FROM pg_constraint f
        JOIN pg_class c ON c.oid=f.conrelid JOIN pg_namespace ns ON ns.oid=c.relnamespace
        JOIN pg_class r ON r.oid=f.confrelid JOIN pg_namespace rs ON rs.oid=r.relnamespace
        WHERE f.contype='f'
    """))
    for schema, child, ref_schema, ref, cols, refs in rows:
        c,p=(schema,child),(ref_schema,ref)
        if p == registry and c in present:
            if list(cols) != ["tenant_id"] or list(refs) != ["id"]:
                raise RuntimeError("Invalid tenant reference")
            linked.add(c)
        if p in present:
            if c not in present or "tenant_id" not in cols or "tenant_id" not in refs or cols.index("tenant_id") != refs.index("tenant_id"):
                raise RuntimeError(f"Non-tenant foreign key prevents reset: {c} {p} {cols} {refs}")
            if c != p:
                edges[p].add(c)
        if p in {registry,credentials} and c not in present | {credentials, integrations, trello_boards, trello_hooks}:
            raise RuntimeError("Unknown inbound reference prevents reset")
    if linked != present:
        raise RuntimeError("Missing tenant foreign key")
    try:
        return list(TopologicalSorter(edges).static_order())
    except CycleError as exc:
        raise RuntimeError("Cyclic tenant relationships prevent reset") from exc


def _qualified(db, key):
    quote = db.get_bind().dialect.identifier_preparer.quote_identifier
    return ".".join(quote(x) for x in key)


def _purge_media(db, tenant_id):
    """Exact namespace, never follow symlinks or delete another prefix."""
    base = Path(settings.flocki_media_base_path).resolve()
    root = base / str(tenant_id)
    prefix = str(tenant_id) + "/"
    if root.is_symlink():
        raise RuntimeError("Unexpected demo media symlink")
    rows = db.execute(text("SELECT store, address, filename FROM media_items WHERE tenant_id=:id"), {"id":tenant_id}).all()
    needs_s3 = settings.flocki_media_store == "s3" or any(row.store=="s3" for row in rows)
    for row in rows:
        if row.store == "local":
            if not Path(row.address).resolve().is_relative_to(root):
                raise RuntimeError("Unexpected demo media path")
        elif row.store == "s3":
            if not row.filename.startswith(prefix) or row.address != f"s3://{settings.flocki_s3_bucket_name}/{row.filename}":
                raise RuntimeError("Unexpected demo media object")
        else:
            raise RuntimeError("Unknown demo media store")
    if needs_s3 or (settings.flocki_s3_access_key and settings.flocki_s3_secret_access_key):
        client = boto3.client("s3",region_name=settings.flocki_s3_region_name,
            aws_access_key_id=settings.flocki_s3_access_key or None,
            aws_secret_access_key=settings.flocki_s3_secret_access_key or None)
        bucket = settings.flocki_s3_bucket_name
        # Failed uploads may leave multipart parts that are not visible as
        # objects. Abort only uploads whose key is in the exact tenant prefix.
        def uploads():
            for page in client.get_paginator("list_multipart_uploads").paginate(Bucket=bucket,Prefix=prefix):
                yield from page.get("Uploads",[])
        for upload in list(uploads()):
            if not upload["Key"].startswith(prefix):
                raise RuntimeError("Unexpected multipart upload outside demo prefix")
            client.abort_multipart_upload(Bucket=bucket,Key=upload["Key"],UploadId=upload["UploadId"])
        if next(uploads(),None):
            raise RuntimeError("Demo multipart uploads remain")
        # Delete every version and delete marker, not just hide current keys.
        # The same prefix also covers objects orphaned by failed uploads.
        status = client.get_bucket_versioning(Bucket=bucket).get("Status")
        if status in {"Enabled","Suspended"}:
            def versions():
                for page in client.get_paginator("list_object_versions").paginate(Bucket=bucket,Prefix=prefix):
                    yield from ({"Key":v["Key"],"VersionId":v["VersionId"]} for v in page.get("Versions",[])+page.get("DeleteMarkers",[]))
            for obj in list(versions()):
                if not obj["Key"].startswith(prefix):
                    raise RuntimeError("Unexpected object outside demo prefix")
                client.delete_object(Bucket=bucket,**obj)
            if next(versions(),None):
                raise RuntimeError("Demo media versions remain")
        def objects():
            for page in client.get_paginator("list_objects_v2").paginate(Bucket=bucket,Prefix=prefix):
                yield from (o["Key"] for o in page.get("Contents",[]))
        for key in list(objects()):
            if status in {"Enabled","Suspended"}:
                raise RuntimeError("Unexpected object remains after version cleanup")
            if not key.startswith(prefix):
                raise RuntimeError("Unexpected object outside demo prefix")
            client.delete_object(Bucket=bucket,Key=key)
        if next(objects(),None):
            raise RuntimeError("Demo media objects remain")
    if root.exists():
        if not root.is_dir() or not shutil.rmtree.avoids_symlink_attacks:
            raise RuntimeError("Unsafe local media cleanup")
        shutil.rmtree(root)
    if root.exists() or root.is_symlink():
        raise RuntimeError("Demo media remains")


def rotate_demo_tenant(*, slug: str, expected_tenant_id: UUID, admin_email: str,
                       confirmation: str, keep_demo: bool) -> dict:
    if normalize_slug(slug) != slug or slug == "citychurch" or confirmation != slug:
        raise HTTPException(422,"Type the exact demo subdomain to confirm")
    if not isinstance(expected_tenant_id,UUID):
        raise HTTPException(422,"Invalid expected tenant")
    # Quarantine first, durably. Any partial storage or SQL failure remains
    # suspended with the original UUID. Retrying the exact same request is safe.
    with SessionLocal() as db:
        bind_control_session(db)
        _lock(db,expected_tenant_id)
        row = _target(db,slug,expected_tenant_id)
        row.status = "suspended"
        db.commit()
    old = TenantContext(expected_tenant_id,slug,"suspended",True)
    new_id = uuid4()
    try:
        with tenant_context(old), SessionLocal() as db:
            bind_setup_session(db)
            _lock(db,expected_tenant_id)
            row = _target(db,slug,expected_tenant_id)
            if row.status != "suspended":
                raise HTTPException(409,"Demo reset is not quarantined")
            order = _catalogue_order(db)
            _purge_media(db,expected_tenant_id)
            for key in order:
                qualified = _qualified(db,key)
                db.execute(text(f"DELETE FROM {qualified} WHERE tenant_id=:id"),{"id":expected_tenant_id})
            db.execute(text("DELETE FROM public.tenant_provisioning_credentials WHERE tenant_id=:id"),{"id":expected_tenant_id})
            if db.scalar(text("SELECT to_regclass('public.telegram_integrations')")):
                db.execute(text("DELETE FROM public.telegram_integrations WHERE tenant_id=:id"),{"id":expected_tenant_id})
            if db.scalar(text("SELECT to_regclass('public.trello_board_registry')")):
                db.execute(text("DELETE FROM public.trello_board_registry WHERE tenant_id=:id"),{"id":expected_tenant_id})
            if db.scalar(text("SELECT to_regclass('public.trello_webhook_registrations')")):
                db.execute(text("DELETE FROM public.trello_webhook_registrations WHERE tenant_id=:id"),{"id":expected_tenant_id})
            for key in order:
                qualified = _qualified(db,key)
                if db.scalar(text(f"SELECT EXISTS(SELECT 1 FROM {qualified} WHERE tenant_id=:id)"),{"id":expected_tenant_id}):
                    raise RuntimeError("Tenant rows remain")
            db.delete(row)
            db.flush()
            db.add(Tenant(id=new_id,slug=slug,status="pending_setup",is_demo=keep_demo))
            db.flush()
            with tenant_context(TenantContext(new_id,slug,"pending_setup",keep_demo)):
                token = issue_token(db,admin_email=admin_email,created_by="platform-demo-reset")
            return {"slug":slug,"admin_email":admin_email.strip().casefold(),
                    "setup_url":f"https://{slug}.flocki.cloud/","token":token,
                    "expires_in_hours":24,"created":True,"is_demo":keep_demo,
                    "tenant_id":str(new_id),"cleanup_state":"complete"}
    except HTTPException:
        raise
    except Exception as exc:
        # Never return object paths, credentials or internal details.
        raise HTTPException(503,"Demo reset not completed; old workspace remains suspended. Retry after resolving cleanup.") from exc
