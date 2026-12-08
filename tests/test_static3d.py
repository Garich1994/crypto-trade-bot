"""Phase 11: раздача 3D Headquarters под /3d/ — вход по сессии, роли, защита путей, заголовки, кэш, выключено без CP_3D_DIR."""
from __future__ import annotations

import os
import unittest
import tempfile
from pathlib import Path

from tests.test_corp_api import CorpApiBase
from tests.test_http import A, OWNER, bearer

_TMP = tempfile.TemporaryDirectory()
ROOT = Path(_TMP.name) / "current"
(ROOT / "assets").mkdir(parents=True)
(ROOT / "app.html").write_text("<!doctype html><title>3D</title>", encoding="utf-8")
(ROOT / "build.json").write_text('{"build_id":"t"}', encoding="utf-8")
(ROOT / "assets" / "app-abc123.js").write_text("console.log(1)", encoding="utf-8")
(ROOT / ".secret").write_text("x", encoding="utf-8")
(Path(_TMP.name) / "outside.txt").write_text("nope", encoding="utf-8")


class Static3d(CorpApiBase):
    extra_env = {"CORP_API_ENABLED": "1", "CP_3D_DIR": str(ROOT), "RATE_LIMIT_SCALE": "50"}

    async def test_guest_user_owner(self):
        r = await self.client.get("/3d/app.html", headers={"Accept": "text/html"}, allow_redirects=False)
        self.assertEqual((r.status, r.headers["Location"]), (302, "/"))            # гость-навигация → на главную
        r = await self.client.get("/3d/build.json", allow_redirects=False)
        self.assertEqual(r.status, 401)
        ta = await self.login(A)
        self.assertEqual((await self.client.get("/3d/app.html", headers=bearer(ta))).status, 403)
        self.client.session.cookie_jar.clear()
        to = await self.login(OWNER)
        r = await self.client.get("/3d/", headers=bearer(to))
        self.assertEqual(r.status, 200)
        self.assertIn("<title>3D</title>", await r.text())
        self.assertIn("frame-ancestors 'self'", r.headers["Content-Security-Policy"])
        self.assertEqual(r.headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(r.headers["Cache-Control"], "private, no-cache")

    async def test_paths_cache_and_methods(self):
        to = await self.login(OWNER)
        h = bearer(to)
        for bad in ("/3d/../outside.txt", "/3d/%2e%2e/outside.txt", "/3d/.secret", "/3d/assets", "/3d/nope.js", "/3d/assets/../../outside.txt"):
            r = await self.client.get(bad, headers=h)
            self.assertIn(r.status, (400, 404), bad)
        r = await self.client.get("/3d/assets/app-abc123.js", headers=h)
        self.assertEqual(r.status, 200)
        self.assertIn("immutable", r.headers["Cache-Control"])
        self.assertEqual((await self.client.post("/3d/app.html", headers=bearer(to, write=True))).status, 405)
        self.assertEqual((await self.client.get("/3d/build.json", headers=h)).status, 200)


class Static3dOff(CorpApiBase):
    extra_env = {"CORP_API_ENABLED": "1", "CP_3D_DIR": ""}

    async def test_disabled_without_dir(self):
        to = await self.login(OWNER)
        self.assertEqual((await self.client.get("/3d/app.html", headers=bearer(to))).status, 404)


if __name__ == "__main__":
    import unittest
    unittest.main()


class Static3dReleaseLayout(unittest.TestCase):
    """CP_3D_DIR=/app/3d (как в docker-compose) со ссылкой current -> releases/<build>: раздаётся current,
    переключение ссылки действует без перезапуска."""

    def test_current_symlink_layout(self):
        from corp import static3d
        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            for b in ("cp3d-a", "cp3d-b"):
                (base / "releases" / b).mkdir(parents=True)
                (base / "releases" / b / "app.html").write_text(b, encoding="utf-8")
            try:
                os.symlink("releases/cp3d-a", base / "current", target_is_directory=True)
            except (OSError, NotImplementedError):
                self.skipTest("символические ссылки недоступны в этой среде")
            root = static3d.root_dir({"CP_3D_DIR": str(base)})
            self.assertEqual(root, base / "current")
            self.assertEqual(static3d._safe_file(root, "app.html").read_text(encoding="utf-8"), "cp3d-a")
            (base / "current").unlink()
            os.symlink("releases/cp3d-b", base / "current", target_is_directory=True)
            self.assertEqual(static3d._safe_file(root, "app.html").read_text(encoding="utf-8"), "cp3d-b")
            self.assertIsNone(static3d._safe_file(root, "../releases/cp3d-a/app.html"))
