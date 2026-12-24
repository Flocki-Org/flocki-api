"""Real PostgreSQL destructive reset tests (disposable test DB only)."""
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import select, text

from src.app.database import SessionLocal
from src.app.config import settings
from src.app.tenancy.context import TenantContext, tenant_context
from src.app.tenancy.demo_purge import rotate_demo_tenant
from src.app.tenancy.models import Tenant, ProvisioningCredential
from src.app.tenancy.provisioning import issue_token, hash_token
from src.app.tenancy.session import bind_control_session, bind_setup_session
from src.app.people.models.database.models import Person

def _make_tenant(slug, demo):
    ident = uuid4()
    with SessionLocal() as db:
        bind_control_session(db)
        db.add(Tenant(id=ident,slug=slug,status="pending_setup",is_demo=demo))
        db.flush()
        with tenant_context(TenantContext(ident,slug,"pending_setup",demo)):
            token = issue_token(db,admin_email="owner@example.invalid")
    with tenant_context(TenantContext(ident,slug,"pending_setup",demo)),SessionLocal() as db:
        bind_setup_session(db)
        db.add(Person(first_name="Fixture",last_name=slug))
        db.execute(text("UPDATE public.tenants SET status='active' WHERE id=:id"),{"id":ident})
        db.commit()
    return ident,token

def test_demo_reset_hard_deletes_and_keeps_other_tenant(initialized_app_database,tmp_path,monkeypatch):
    monkeypatch.setattr(settings,"flocki_media_base_path",str(tmp_path))
    monkeypatch.setattr(settings,"flocki_media_store","local")
    monkeypatch.setattr(settings,"flocki_s3_access_key","")
    monkeypatch.setattr(settings,"flocki_s3_secret_access_key","")
    demo_slug="demoreset-"+uuid4().hex[:8]
    real_slug="realkeep-"+uuid4().hex[:8]
    demo,old_token=_make_tenant(demo_slug,True)
    real,_=_make_tenant(real_slug,False)
    for ident in (demo,real):
        folder=tmp_path/str(ident)
        folder.mkdir()
        (folder/"orphan").write_text("fixture")
    with pytest.raises(HTTPException) as denied:
        rotate_demo_tenant(slug=real_slug,expected_tenant_id=real,admin_email="owner@example.invalid",confirmation=real_slug,keep_demo=False)
    assert denied.value.status_code==409
    with pytest.raises(HTTPException):
        rotate_demo_tenant(slug=demo_slug,expected_tenant_id=uuid4(),admin_email="owner@example.invalid",confirmation=demo_slug,keep_demo=False)
    with pytest.raises(HTTPException):
        rotate_demo_tenant(slug=demo_slug,expected_tenant_id=demo,admin_email="owner@example.invalid",confirmation="WRONG",keep_demo=False)
    result=rotate_demo_tenant(slug=demo_slug,expected_tenant_id=demo,admin_email="owner@example.invalid",confirmation=demo_slug,keep_demo=False)
    assert result["cleanup_state"]=="complete"
    assert result["tenant_id"]!=str(demo) and not result["is_demo"]
    assert not (tmp_path/str(demo)).exists()
    assert (tmp_path/str(real)/"orphan").exists()
    with SessionLocal() as db:
        bind_control_session(db)
        assert db.get(Tenant,demo) is None
        new=db.scalar(select(Tenant).where(Tenant.slug==demo_slug))
        assert new.status=="pending_setup" and not new.is_demo
        assert db.scalar(select(ProvisioningCredential).where(ProvisioningCredential.token_hash==hash_token(old_token))) is None
        assert db.scalar(select(ProvisioningCredential).where(ProvisioningCredential.tenant_id==new.id)) is not None
    with tenant_context(TenantContext(real,real_slug,"active")),SessionLocal() as db:
        bind_setup_session(db)
        assert db.scalar(select(Person).where(Person.last_name==real_slug)) is not None
    with pytest.raises(HTTPException):
        rotate_demo_tenant(slug=demo_slug,expected_tenant_id=demo,admin_email="owner@example.invalid",confirmation=demo_slug,keep_demo=False)


def test_partial_media_failure_quarantines_and_can_retry(initialized_app_database,tmp_path,monkeypatch):
    monkeypatch.setattr(settings,"flocki_media_base_path",str(tmp_path))
    monkeypatch.setattr(settings,"flocki_media_store","local")
    monkeypatch.setattr(settings,"flocki_s3_access_key","")
    monkeypatch.setattr(settings,"flocki_s3_secret_access_key","")
    slug="demoretry-"+uuid4().hex[:8]
    ident,token=_make_tenant(slug,True)
    other=tmp_path/"sentinel"
    other.mkdir()
    (other/"keep").write_text("fixture")
    path=tmp_path/str(ident)
    path.symlink_to(other,target_is_directory=True)
    args=dict(slug=slug,expected_tenant_id=ident,admin_email="owner@example.invalid",confirmation=slug,keep_demo=True)
    with pytest.raises(HTTPException) as failure:
        rotate_demo_tenant(**args)
    assert failure.value.status_code==503
    assert (other/"keep").exists()
    with SessionLocal() as db:
        bind_control_session(db)
        assert db.get(Tenant,ident).status=="suspended"
        assert db.scalar(select(ProvisioningCredential).where(ProvisioningCredential.token_hash==hash_token(token))) is not None
    path.unlink()
    result=rotate_demo_tenant(**args)
    assert result["is_demo"] and result["cleanup_state"]=="complete"
    assert (other/"keep").exists()


def test_shared_guard_prevents_rotation_and_stale_demo_guard_rejected(initialized_app_database,tmp_path,monkeypatch):
    from src.app.tenancy.demo_lock import demo_request_guard
    monkeypatch.setattr(settings,"flocki_media_base_path",str(tmp_path))
    monkeypatch.setattr(settings,"flocki_media_store","local")
    monkeypatch.setattr(settings,"flocki_s3_access_key","")
    monkeypatch.setattr(settings,"flocki_s3_secret_access_key","")
    slug="demoguard-"+uuid4().hex[:8]
    ident,_=_make_tenant(slug,True)
    old=TenantContext(ident,slug,"active",True)
    args=dict(slug=slug,expected_tenant_id=ident,admin_email="owner@example.invalid",confirmation=slug,keep_demo=False)
    with demo_request_guard(old):
        with pytest.raises(HTTPException) as conflict:
            rotate_demo_tenant(**args)
        assert conflict.value.status_code==409
    rotate_demo_tenant(**args)
    with pytest.raises(HTTPException):
        with demo_request_guard(old):
            pass


def test_composite_fk_repair_legacy_truncated_name_collision(initialized_app_database):
    from src.app.database import engine
    from src.app.tenancy.migrate import repair_composite_tenant_foreign_keys
    table = "public.domain_notification_access_requests"
    with engine.connect() as conn:
        transaction=conn.begin()
        try:
            original=conn.scalar(text("""
                SELECT c.conname FROM pg_constraint c
                WHERE c.conrelid='public.domain_notification_access_requests'::regclass
                AND c.confrelid='public.domain_notification_deliveries'::regclass
                AND c.contype='f'
            """))
            assert original
            quote=conn.dialect.identifier_preparer.quote_identifier
            # Restore the shape of the old missed FK inside a rolled-back
            # DDL transaction. Never alter schema outside this test.
            conn.execute(text(f"ALTER TABLE {table} DROP CONSTRAINT {quote(original)}"))
            conn.execute(text(f"ALTER TABLE {table} ADD CONSTRAINT old_collision_delivery_fk FOREIGN KEY (delivery_id) REFERENCES public.domain_notification_deliveries(id) ON DELETE CASCADE"))
            repair_composite_tenant_foreign_keys(conn)
            fks=conn.execute(text("""
                SELECT ARRAY(SELECT a.attname FROM unnest(c.conkey) WITH ORDINALITY v(n,i)
                  JOIN pg_attribute a ON a.attrelid=c.conrelid AND a.attnum=v.n ORDER BY v.i)
                FROM pg_constraint c WHERE c.conrelid='public.domain_notification_access_requests'::regclass
                AND c.confrelid='public.domain_notification_deliveries'::regclass AND c.contype='f'
            """)).scalars().all()
            assert fks==[["tenant_id","delivery_id"]]
            repair_composite_tenant_foreign_keys(conn)
        finally:
            transaction.rollback()


def test_s3_media_cleanup_versions_and_multipart_exact_prefix(tmp_path,monkeypatch):
    from types import SimpleNamespace
    from src.app.tenancy import demo_purge
    ident=uuid4()
    prefix=f"{ident}/"
    monkeypatch.setattr(settings,"flocki_media_base_path",str(tmp_path))
    monkeypatch.setattr(settings,"flocki_media_store","s3")
    monkeypatch.setattr(settings,"flocki_s3_bucket_name","fixture")
    class FakeClient:
        versions=[{"Key":prefix+"old","VersionId":"one"}]
        markers=[{"Key":prefix+"old","VersionId":"marker"}]
        uploads=[{"Key":prefix+"pending","UploadId":"upload"}]
        removed=[]
        def get_paginator(self,name):
            def pages(**args):
                assert args=={"Bucket":"fixture","Prefix":prefix}
                if name=="list_object_versions": return [{"Versions":self.versions.copy(),"DeleteMarkers":self.markers.copy()}]
                if name=="list_multipart_uploads": return [{"Uploads":self.uploads.copy()}]
                assert name=="list_objects_v2"
                return [{"Contents":[]}]
            return SimpleNamespace(paginate=pages)
        def get_bucket_versioning(self,**kwargs): return {"Status":"Enabled"}
        def delete_object(self,**kwargs):
            assert kwargs["Key"].startswith(prefix)
            self.removed.append(kwargs["VersionId"])
            self.versions=[v for v in self.versions if v["VersionId"]!=kwargs["VersionId"]]
            self.markers=[v for v in self.markers if v["VersionId"]!=kwargs["VersionId"]]
        def abort_multipart_upload(self,**kwargs):
            assert kwargs["Key"].startswith(prefix)
            self.removed.append(kwargs["UploadId"])
            self.uploads=[]
    client=FakeClient()
    monkeypatch.setattr(demo_purge.boto3,"client",lambda *args,**kwargs:client)
    db=SimpleNamespace(execute=lambda *a,**kw:SimpleNamespace(all=lambda:[]))
    demo_purge._purge_media(db,ident)
    assert set(client.removed)=={"one","marker","upload"}


def test_demo_request_burst_queues_without_extra_db_connections(initialized_app_database, monkeypatch):
    import asyncio
    import httpx
    from fastapi import FastAPI
    from starlette.concurrency import run_in_threadpool
    from src.app.database import engine, REQUEST_POOL_SIZE, DEMO_GUARD_POOL_SIZE
    from src.app.tenancy.context import require_tenant
    from src.app.tenancy.demo_lock import _guard_engine
    from src.app.tenancy.middleware import TenantGatewayMiddleware
    from src.app.tenancy.session import bind_request_session

    slug = "demoburst-" + uuid4().hex[:8]
    ident, _ = _make_tenant(slug, True)
    other_slug = "demoburst-" + uuid4().hex[:8]
    other_id, _ = _make_tenant(other_slug, True)
    expected = {slug: ident, other_slug: other_id}
    secret = "fixture-" + "x" * 40
    monkeypatch.setenv("RENDER", "true")
    monkeypatch.setenv("FLOCKI_GATEWAY_SECRET", secret)
    app = FastAPI()
    app.add_middleware(TenantGatewayMiddleware)
    active = 0
    peak = 0

    @app.get("/probe")
    async def probe():
        nonlocal active, peak
        tenant = require_tenant()
        assert tenant.id == expected[tenant.slug]
        active += 1
        peak = max(peak, active)
        assert _guard_engine().pool.checkedout() <= DEMO_GUARD_POOL_SIZE
        try:
            def read():
                with SessionLocal() as db:
                    bind_request_session(db)
                    assert db.scalar(text("SELECT current_setting('flocki.tenant_id')")) == str(tenant.id)
                    # Query without an explicit application tenant filter: RLS must protect other rows.
                    return db.execute(text("SELECT last_name FROM people")).scalars().all()
            names = await run_in_threadpool(read)
            await asyncio.sleep(0.025)
            return {"slug": tenant.slug, "names": names}
        finally:
            active -= 1

    async def burst():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
            slugs = [slug, other_slug] * 6
            responses = await asyncio.gather(*(c.get("/probe", headers={
                "X-Flocki-Tenant": requested, "X-Flocki-Gateway-Secret": secret,
            }) for requested in slugs))
            assert all(r.status_code == 200 for r in responses)
            assert [r.json() for r in responses] == [{"slug": requested, "names": [requested]} for requested in slugs]

    asyncio.run(asyncio.wait_for(burst(), timeout=30))
    assert peak == DEMO_GUARD_POOL_SIZE == 2
    assert engine.pool.size() == REQUEST_POOL_SIZE == 4
    assert _guard_engine().pool.size() == DEMO_GUARD_POOL_SIZE
    assert _guard_engine().pool.checkedout() == 0
    assert _guard_engine().pool.overflow() == 0
