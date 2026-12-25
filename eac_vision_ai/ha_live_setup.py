"""Opt-in provisioning from the add-on console. No Web or LAN route invokes this."""
import asyncio
import itertools
import json
import os
import re
import socket
import sys

import aiohttp

import core
import ha_live


class SetupError(Exception):
    pass


def source_options(host, cid):
    if not re.fullmatch(r"[a-z0-9-]+-eac-vision-ai", host) or not ha_live.ID.fullmatch(cid):
        raise SetupError("Origine locale non valida")
    root = f"http://{host}:{ha_live.PORT}/camera/{cid}/"
    return {"stream_source": root+"live.ts", "still_image_url": root+"preview.jpg",
            "username": cid, "password": ha_live.provision(cid),
            "advanced": {"authentication":"basic", "framerate":2, "verify_ssl":True,
                         "limit_refetch_to_url_change": False}}


async def setup(cid, label, slug):
    if not re.fullmatch("[a-z0-9_]{1,55}", slug) or not 1 <= len(label) <= 68:
        raise SetupError("Nome non valido")
    cameras = json.loads((core.DATA / "vision.json").read_text())["cameras"]
    if cid not in cameras or not ha_live.ID.fullmatch(cid):
        raise SetupError("Telecamera non configurata")
    target = "camera.eac_vision_" + slug
    title = "EAC Vision " + label
    token = os.environ["SUPERVISOR_TOKEN"]
    opts = source_options(socket.gethostname(), cid)
    match = [r for r in json.loads((core.HA_CONFIG / ".storage/core.config_entries").read_text())
             ["data"]["entries"] if r.get("domain") == "generic"
             and r.get("options",{}).get("stream_source") == opts["stream_source"]]
    if len(match) > 1:
        raise SetupError("Più sorgenti corrispondenti. Nessuna modifica.")
    if match and match[0]["options"].get("password") != opts["password"]:
        raise SetupError("Configurazione esistente diversa. Nessuna modifica.")
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=48), trust_env=False) as session:
        async def submit(step, fields):
            async with session.post("http://supervisor/core/api/config/config_entries/flow" + step,
                    json=fields, allow_redirects=False,headers={"Authorization":"Bearer "+token}) as response:
                if response.status != 200:
                    raise SetupError("Configurazione HA HTTP "+str(response.status))
                return await response.json()

        async with session.ws_connect("ws://supervisor/core/websocket") as ws:
            if (await ws.receive_json()).get("type") != "auth_required":
                raise SetupError("Sessione HA non valida")
            await ws.send_json({"type":"auth","access_token":token})
            if (await ws.receive_json()).get("type") != "auth_ok":
                raise SetupError("Accesso HA non disponibile")
            ids = itertools.count(1)

            async def call(method, **params):
                seq = next(ids)
                await ws.send_json({"id":seq, "type":method, **params})
                msg = await ws.receive_json(timeout=10)
                if msg.get("id") != seq or not msg.get("success"):
                    raise SetupError("HA non ha confermato "+method)
                return msg.get("result")

            rows = await call("config/entity_registry/list")
            existing = next((r for r in rows if r["entity_id"] == target), None)
            if existing and (not match or match[0]["entry_id"] != existing["config_entry_id"]):
                raise SetupError("ID entità già in uso")
            if match:
                entry = match[0]["entry_id"]
            else:
                flow = await submit("",{"handler":"generic", "show_advanced_options":False})
                if flow.get("step_id") != "user":
                    raise SetupError("Inizio configurazione non disponibile")
                path = "/" + flow["flow_id"]
                preview = await submit(path, opts)
                if preview.get("step_id") != "user_confirm":
                    errors = {v for v in preview.get("errors",{}).values()
                              if isinstance(v,str) and re.fullmatch("[a-z_]{1,48}",v)}
                    raise SetupError("Verifica HA fallita " + " ".join(sorted(errors)))
                done = await submit(path, {"confirmed_ok": True})
                if done.get("type") != "create_entry":
                    raise SetupError("HA non ha confermato la creazione")
                entry = done["result"]["entry_id"]
            for _ in range(10):
                items = [r for r in await call("config/entity_registry/list")
                         if r.get("config_entry_id")==entry and r["entity_id"].startswith("camera.")
                         and r.get("platform") == "generic"]
                if len(items)==1:
                    break
                await asyncio.sleep(.5)
            if len(items)!=1:
                raise SetupError("Attesa entità HA")
            old = items[0]["entity_id"]
            if old != target:
                await call("config/entity_registry/update", entity_id=old, new_entity_id=target, name=title)
            await call("config_entries/update",entry_id=entry,title=title)
            if not any(r["entity_id"]==target and r.get("config_entry_id")==entry
                       for r in await call("config/entity_registry/list")):
                raise SetupError("Verifica ID non riuscita")
            print(target, "OK",flush=True)


if __name__ == "__main__":
    try:
        if len(sys.argv)!=4:
            raise SetupError('Uso: python ha_live_setup.py ID "Nome" nome_breve')
        asyncio.run(setup(*sys.argv[1:]))
    except SetupError as exc:
        sys.exit(str(exc))
    except Exception as exc:
        sys.exit("Configurazione interrotta ("+type(exc).__name__+")")
