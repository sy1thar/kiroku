import asyncio
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base
from app.models import Character, ExternalMapping, Media
from app.services.importers.base import upsert_character_from_external, upsert_media_from_external


def test_external_mapping_prevents_duplicates():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    Base.metadata.create_all(bind=engine)

    async def run():
        with SessionLocal() as db:
            m1 = await upsert_media_from_external(
                db,
                provider="anilist",
                external_id="154587",
                external_url="https://anilist.co/anime/154587",
                media_type="anime",
                canonical_title="Frieren: Beyond Journey's End",
                release_year=2023,
                rating=9.1,
                synopsis_en="<p>An elf mage travels northward after the Demon King's defeat.</p>",
            )
            m2 = await upsert_media_from_external(
                db,
                provider="anilist",
                external_id="154587",
                external_url="https://anilist.co/anime/154587",
                media_type="anime",
                canonical_title="Frieren: Beyond Journey's End",
                release_year=2023,
                rating=9.2,
                synopsis_en="Updated synopsis",
            )
            assert m1.id == m2.id

            c1 = await upsert_character_from_external(
                db,
                provider="anilist",
                external_id="176754",
                external_url="https://anilist.co/character/176754",
                canonical_name="Frieren",
                hair_color="white",
                eye_color="green",
                media_id=m1.id,
                role="main",
                voice_actor="Atsumi Tanezaki",
            )
            c2 = await upsert_character_from_external(
                db,
                provider="anilist",
                external_id="176754",
                external_url="https://anilist.co/character/176754",
                canonical_name="Frieren",
                media_id=m1.id,
                role="main",
            )
            db.commit()

            assert c1.id == c2.id
            assert len(db.scalars(select(Media)).all()) == 1
            assert len(db.scalars(select(Character)).all()) == 1
            assert len(db.scalars(select(ExternalMapping)).all()) == 2

    asyncio.run(run())


def test_steamspy_cursor_advances_across_1000_game_page(monkeypatch):
    import httpx
    from app.models import SyncCursor
    from app.services.importers.batch import import_batch_from_games

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    Base.metadata.create_all(bind=engine)

    # 25 games on SteamSpy page=1 (starts at cursor.next_page=11 -> offset_units=10 -> steam_page=1, start=0)
    steamspy_page1 = {
        str(5000 + i): {"appid": 5000 + i, "name": f"Steam Game {i}"}
        for i in range(25)
    }

    class FakeResp:
        def __init__(self, payload, status_code=200):
            self._payload = payload
            self.status_code = status_code

        def raise_for_status(self):
            if self.status_code >= 400:
                raise httpx.HTTPStatusError("err", request=httpx.Request("GET", "https://x"), response=self)

        def json(self):
            return self._payload

    class FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, params=None):
            if "steamspy.com" in url:
                assert params == {"request": "all", "page": 1}
                return FakeResp(steamspy_page1)
            appid = int((params or {})["appids"])
            return FakeResp({str(appid): {"success": True, "data": {"name": f"Game {appid}", "short_description": "Fun RPG", "genres": [{"description": "RPG"}], "release_date": {"date": "1 Jan, 2024"}, "header_image": "https://img.example/g.jpg"}}})

    async def noop_tr(text, target="ru"):
        return text, False

    monkeypatch.setattr("app.services.importers.batch.httpx.AsyncClient", FakeClient)
    monkeypatch.setattr("app.services.importers.base.translate_text", noop_tr)

    async def run():
        with SessionLocal() as db:
            db.add(SyncCursor(provider="steam", category="game", next_page=11, total_imported=100))
            db.commit()

            w1 = await import_batch_from_games(db, count=10, locale="en", turbo=True)
            assert w1["imported_count"] == 10
            assert w1["next_page"] == 12
            assert w1["has_next_page"] is True

            w2 = await import_batch_from_games(db, count=10, locale="en", turbo=True)
            assert w2["imported_count"] == 10
            assert w2["next_page"] == 13
            assert w2["has_next_page"] is True

            ids = {m.external_id for m in db.scalars(select(ExternalMapping).where(ExternalMapping.provider == "steam")).all()}
            # Wave 1 imported 5000..5009, Wave 2 imported 5010..5019 without skipping 900 games
            assert ids == {str(5000 + i) for i in range(20)}

    asyncio.run(run())


def test_anilist_broke_mid_page_and_turbo_mode(monkeypatch):
    import httpx
    from app.services.importers.anilist import import_batch_from_anilist

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    Base.metadata.create_all(bind=engine)

    translate_calls = []
    char_per_page_seen = []

    async def tracked_tr(text, target="ru"):
        translate_calls.append(text)
        return f"TR:{text}", "ai_draft"

    media_rows = [
        {
            "id": 9100 + i,
            "siteUrl": f"https://anilist.co/anime/{9100 + i}",
            "title": {"english": f"Turbo Anime {i}", "romaji": f"Turbo Anime {i}", "native": "アニメ"},
            "description": f"Story {i}",
            "startDate": {"year": 2024},
            "status": "FINISHED",
            "averageScore": 80,
            "popularity": 1000 - i,
            "genres": ["Action"],
            "coverImage": {"extraLarge": "https://img.example/a.jpg"},
            "characters": {"edges": []},
        }
        for i in range(4)
    ]

    class FakeResp:
        status_code = 200

        def raise_for_status(self):
            pass

        def json(self):
            return {"data": {"Page": {"pageInfo": {"hasNextPage": True}, "media": media_rows}}}

    class FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json=None, headers=None):
            char_per_page_seen.append((json or {}).get("variables", {}).get("charPerPage"))
            return FakeResp()

    monkeypatch.setattr("app.services.importers.anilist.httpx.AsyncClient", FakeClient)
    monkeypatch.setattr("app.services.importers.base.translate_text", tracked_tr)

    async def run():
        with SessionLocal() as db:
            # Wave 1 picks first 2 from 4-item page -> breaks mid-page, keeps next_page == 1!
            w1 = await import_batch_from_anilist(db, category="anime", per_page=2, locale="ru", turbo=True)
            assert w1["imported_count"] == 2
            assert w1["next_page"] == 1
            assert char_per_page_seen == [15]
            assert translate_calls == []

            # Wave 2 picks remaining 2 from page 1 -> completes page cleanly and advances next_page to 2
            w2 = await import_batch_from_anilist(db, category="anime", per_page=2, locale="ru", turbo=True)
            assert w2["imported_count"] == 2
            assert w2["next_page"] == 2
            assert translate_calls == []

    asyncio.run(run())
