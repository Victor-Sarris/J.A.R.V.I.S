"""Modo foco, rede, localização, leitura de tela e Blender."""

import json
import re
import socket
import sys
import threading
import time
import types

import pytest


class Player:
    def __init__(self):
        self.said, self.log = [], []

    def request_say(self, text):
        self.said.append(text)

    def write_log(self, text):
        self.log.append(text)


# ── modo foco ─────────────────────────────────────────────────────────────────


@pytest.fixture
def focus(monkeypatch):
    from actions import computer_settings
    from core import appidentity, sfx
    from plugins import focus_mode as f

    f.volume = [70]
    f.closed = []
    f.programs = {}  # pid → (programa, títulos)
    monkeypatch.setattr(f, "_current", None)
    monkeypatch.setattr(sfx, "play", lambda name: None)
    monkeypatch.setattr(computer_settings, "volume_get", lambda: f.volume[-1])
    monkeypatch.setattr(computer_settings, "volume_set", f.volume.append)
    monkeypatch.setattr(appidentity, "_windows_by_pid",
                        lambda: {p: t for p, (_, t) in f.programs.items()})
    monkeypatch.setattr("psutil.process_iter", lambda *a: [
        types.SimpleNamespace(info={"pid": p, "name": n, "exe": f"C:/apps/{n}"})
        for p, (n, _) in f.programs.items()])
    monkeypatch.setattr(appidentity, "request_close",
                        lambda m, timeout=0: (f.closed.append(m.name) or True, ""))
    yield f
    if f._current:
        f._current.cancelled.set()


def test_foco_fecha_programa_nunca_pelo_titulo(focus):
    """WhatsApp Web numa aba não é motivo para fechar o navegador inteiro."""
    focus.programs = {
        71: ("chrome.exe", ["Ana - WhatsApp - Google Chrome"]),
        72: ("Code.exe", ["signal.py - projeto - Visual Studio Code"]),
        73: ("ms-teams.exe", ["Reunião"]), 74: ("Discord.exe", ["#geral"]),
    }
    out = focus.run({"minutes": 25})
    assert sorted(focus.closed) == ["Discord.exe", "ms-teams.exe"]
    assert out.startswith("status=started") and "apps_closed=2" in out


def test_foco_app_que_fechou_no_meio_da_busca(focus, monkeypatch):
    """O WhatsApp sumiu entre as duas olhadas: sobra só a aba com o nome dele."""
    looks = iter([["WhatsApp.exe", "chrome.exe"]] + [["chrome.exe"]] * 9)
    monkeypatch.setattr("psutil.process_iter", lambda *a: [
        types.SimpleNamespace(info={"pid": 71, "name": n, "exe": n}) for n in next(looks)])
    focus.programs = {71: ("chrome.exe", ["Ana - WhatsApp - Google Chrome"])}
    focus.run({"minutes": 25})
    assert focus.closed == []


def test_foco_quanto_falta_mais_tempo_e_cancelar(focus):
    assert focus.run({"action": "status"}).startswith("status=failed")
    focus.run({"minutes": 25})
    assert '"25 minutos"' in focus.run({"action": "status"})
    assert '"35 minutos"' in focus.run({"action": "extend"})
    assert focus.volume[-1] == 30
    assert "volume_restored=true" in focus.run({"action": "stop"})
    assert focus.volume[-1] == 70
    assert focus.run({"action": "status"}).startswith("status=failed")


def test_foco_nao_mexe_no_volume_que_a_pessoa_mudou(focus):
    focus.run({"minutes": 25})
    focus.volume.append(55)
    assert "volume_restored=false" in focus.run({"action": "stop"})
    assert focus.volume[-1] == 55


def test_foco_nao_aumenta_volume_baixo(focus):
    focus.volume.append(10)
    focus.run({"minutes": 25})
    assert focus.volume[-1] == 10


def test_foco_novo_troca_o_antigo_e_avisa_uma_vez(focus):
    player = Player()
    focus.run({"minutes": 0.002}, player)
    assert "replaced_previous=true" in focus.run({"minutes": 0.003}, player)
    time.sleep(0.6)
    assert len(player.said) == 1 and "Foco encerrado" in player.said[0]
    assert focus._current is None


def test_pomodoro_com_pausas(focus, monkeypatch):
    player, clock = Player(), [1000.0]
    monkeypatch.setattr(focus.time, "time", lambda: clock[0])
    session = focus._Session(25, 2, 5, None)
    monkeypatch.setattr(focus, "_current", session)

    def jump(self, timeout=None):
        clock[0] += 60
        return False

    monkeypatch.setattr(type(session.cancelled), "wait", jump)
    focus._run_session(session, player)
    said = [re.search(r"\] (\S+ \S+)", s).group(1) for s in player.said]
    assert said == ["Período 1", "Pausa encerrada.", "Foco encerrado."]
    assert 55 * 60 <= clock[0] - 1000 <= 58 * 60


# ── estado da rede ────────────────────────────────────────────────────────────


@pytest.fixture
def net(monkeypatch):
    from plugins import network_plugin as n

    monkeypatch.setattr(n, "_get_local_ip", lambda: (True, "192.168.18.53"))
    monkeypatch.setattr(n, "_check_internet", lambda *a: True)
    monkeypatch.setattr(n, "_latency", lambda: 12.4)
    monkeypatch.setattr(n, "_get_public_ip", lambda *a: (True, "200.1.2.3"))
    monkeypatch.setattr(n, "_gateway", lambda: "192.168.18.1")
    monkeypatch.setattr(n, "_answers", lambda ip: True)
    return n


def test_rede_normal(net):
    out = net.run({})
    assert out.startswith("status=done") and "latency_ms=12" in out and "200.1.2.3" in out


@pytest.mark.parametrize("gateway, latency, router, culprit", [
    ("", None, False, "nenhuma rede"), ("192.168.18.1", 9.0, True, "DNS"),
    ("192.168.18.1", None, True, "operadora"), ("192.168.18.1", None, False, "roteador"),
])
def test_sem_internet_diz_onde_parou(net, monkeypatch, gateway, latency, router, culprit):
    monkeypatch.setattr(net, "_check_internet", lambda *a: False)
    monkeypatch.setattr(net, "_gateway", lambda: gateway)
    monkeypatch.setattr(net, "_latency", lambda: latency)
    monkeypatch.setattr(net, "_answers", lambda ip: router)
    out = net.run({})
    assert out.startswith("status=done") and "connected=false" in out and culprit in out


def test_um_endereco_mudo_nao_esconde_os_outros(net):
    began = time.monotonic()
    assert net._first([lambda: time.sleep(5), lambda: 1 / 0, lambda: "ok"], 3) == "ok"
    assert net._first([lambda: time.sleep(5)], 0.2) is None
    assert time.monotonic() - began < 1


def test_comandos_do_windows_em_portugues(monkeypatch):
    from plugins import network_plugin as n

    monkeypatch.setattr(n, "_OS", "Windows")
    replies = {
        "route": """Rotas ativas:
Endereço de rede          Máscara   Ender. gateway       Interface   Custo
          0.0.0.0          0.0.0.0     192.168.18.1    192.168.18.53     35
          0.0.0.0          0.0.0.0         10.0.0.1        10.0.0.7     90
Rotas persistentes:
          0.0.0.0          0.0.0.0      10.9.9.9  Padrão""",
        "netsh": """    Nome                   : Wi-Fi
    SSID                   : Família 5G
    AP BSSID               : a4:2b:b0:11:22:33
    Banda                  : 5 GHz
    Taxa de recepção (Mbps): 866,7
    Sinal                  : 89%""",
        "ping": "Resposta de 192.168.18.53: Host de destino inacessível.",
    }
    monkeypatch.setattr(n, "_command", lambda cmd, *a, **k: replies[cmd])
    monkeypatch.setattr(n.socket, "create_connection",
                        lambda *a, **k: (_ for _ in ()).throw(OSError()))
    assert n._gateway() == "192.168.18.1"
    assert n._wifi() == "Família 5G (sinal 89%, 5 GHz)"
    assert not n._answers("192.168.18.1")  # "inacessível" não é resposta
    replies["ping"] = "Resposta de 192.168.18.1: bytes=32 tempo=2ms TTL=64"
    assert n._answers("192.168.18.1")


# ── aparelhos na rede ─────────────────────────────────────────────────────────

ARP = """
Interface: 192.168.18.53 --- 0x7
  Endereço IP           Endereço físico      Tipo
  192.168.18.1          a4-2b-b0-11-22-33     dinâmico
  192.168.18.20         da-a1-19-aa-bb-cc     dinâmico
  192.168.18.40         00-00-00-00-00-00     inválido
  192.168.18.255        ff-ff-ff-ff-ff-ff     estático
  224.0.0.22            01-00-5e-00-00-16     estático
"""


@pytest.fixture
def scan(monkeypatch):
    from plugins import network_scanner as n

    n.arp, n.pings = ARP, []

    def run(cmd, **k):
        if cmd[0] == "ping":
            n.pings.append(cmd[-1])
            return types.SimpleNamespace(stdout="TTL=64" if cmd[-1].endswith(".7") else "")
        return types.SimpleNamespace(stdout=n.arp)

    def name(ip):
        if ip.endswith(".1"):
            return ("roteador-casa.lan", [], [])
        raise OSError

    monkeypatch.setattr(n, "_OS", "Windows")
    monkeypatch.setattr(n, "_hidden", dict)
    monkeypatch.setattr(n.subprocess, "run", run)
    monkeypatch.setattr(n.time, "sleep", lambda s: None)
    monkeypatch.setattr(n, "_knock", lambda hosts, source: None)
    monkeypatch.setattr(n, "_local", lambda: ("192.168.18.53", "192.168.18.0/24",
                                              "AA:00:00:00:00:01"))
    monkeypatch.setattr(n, "_router", lambda: "192.168.18.1")
    monkeypatch.setattr(n.socket, "gethostbyaddr", name)
    return n


def test_aparelhos_da_rede(scan):
    out = scan.run({})
    assert "total_found=3" in out and scan.pings == []
    assert "192.168.18.1 = roteador, hostname roteador-casa [A4:2B:B0:11:22:33]" in out
    assert "192.168.18.20 = MAC privado, provavelmente celular" in out
    assert "192.168.18.53 = este PC" in out and "NOVO" not in out


def test_aparelho_novo_e_nome_que_segue_o_aparelho(scan):
    scan.run({})
    assert scan.run({"action": "name", "device": "192.168.18.20",
                     "name": "celular da Ana"}).startswith("status=done")
    scan.arp = ARP.replace("192.168.18.20 ", "192.168.18.77 ") + (
        "  192.168.18.90         3c-22-fb-00-11-22     dinâmico\n")
    out = scan.run({})
    assert "192.168.18.77 = celular da Ana [" in out
    assert "192.168.18.90 = NOVO na rede [3C:22:FB:00:11:22]" in out and "new_devices=1" in out
    assert "NOVO" not in scan.run({})


def test_sem_tabela_volta_para_o_ping(scan):
    scan.arp = ""
    out = scan.run({})
    assert len(scan.pings) == 253 and "192.168.18.7 = sem nome [MAC desconhecido]" in out


def test_caderno_estragado_nao_e_apagado(scan):
    scan._BOOK.write_text('{"AA": ', encoding="utf-8")
    assert "total_found=3" in scan.run({})
    assert scan.run({"action": "name", "device": "192.168.18.1",
                     "name": "x"}).startswith("status=failed")
    assert scan._BOOK.read_text(encoding="utf-8") == '{"AA": '


@pytest.mark.parametrize("subnet", ["8.8.8.0/24", "10.0.0.0/8", "abc"])
def test_so_varre_a_rede_de_casa(scan, subnet):
    assert scan.run({"subnet": subnet}).startswith("status=failed")


def test_varredura_nao_muda_o_programa_inteiro(scan):
    """Já mudou: deixava 0,5 s de limite em toda conexão aberta depois."""
    scan.run({})
    assert socket.getdefaulttimeout() is None


def test_nome_que_demora_nao_segura_a_resposta(scan, monkeypatch):
    monkeypatch.setattr(scan.socket, "gethostbyaddr", lambda ip: threading.Event().wait(3))
    began = time.monotonic()
    scan._hostnames(["10.0.0.%d" % i for i in range(20)], timeout=0.3)
    assert time.monotonic() - began < 1


# ── localização ───────────────────────────────────────────────────────────────

SOBRAL = {"name": "Sobral", "latitude": -3.69, "longitude": -40.35, "admin1": "Ceará",
          "country": "Brasil", "timezone": "America/Fortaleza", "population": 157996}


@pytest.fixture
def where(monkeypatch):
    from plugins import pc_location as p

    p.web = {
        "https://ipapi.co/json/": {"latitude": -3.73, "longitude": -38.52, "city": "Fortaleza",
                                   "region": "Ceará", "country_name": "Brazil",
                                   "timezone": "America/Fortaleza"},
        "https://ipwho.is/": {"success": True, "latitude": -8.05, "longitude": -34.9,
                              "city": "Recife", "timezone": {"id": "America/Recife"}},
        "https://geocoding-api.open-meteo.com/v1/search": {"results": [SOBRAL]},
    }

    def get(url, **k):
        def reply():
            if p.web[url] is None:
                raise OSError("fora do ar")
            return p.web[url]

        return types.SimpleNamespace(raise_for_status=lambda: None, json=reply)

    monkeypatch.setattr("requests.get", get)
    monkeypatch.setattr(p, "_source_windows", lambda: (False, "sem winrt"))
    monkeypatch.setattr(p, "_last_known", None)
    return p


def _in_time(fn, seconds=3):
    """O resultado, ou falha se travar. Travar aqui é travar a conversa."""
    out = []
    t = threading.Thread(target=lambda: out.append(fn()), daemon=True)
    t.start()
    t.join(seconds)
    assert out, "travou"
    return out[0]


def test_perguntar_duas_vezes_nao_trava(where):
    for _ in range(3):
        out = _in_time(lambda: where.run({"action": "current"}))
        assert "Fortaleza" in out and "source=ip" in out


def test_segundo_servico_quando_o_primeiro_falha(where):
    where.web["https://ipapi.co/json/"] = None
    assert "Recife" in where.run({})


def test_mudar_de_lugar_vale_na_hora(where):
    where.run({})
    assert "Sobral, Ceará, Brasil" in where.run({"action": "set_manual", "manual_name": "Sobral"})
    out = where.run({})
    assert "city=Sobral" in out and "source=manual" in out and "accuracy_km=10" in out
    where.run({"action": "clear_manual"})
    assert "Fortaleza" in where.run({})  # e não Sobral por mais 24 horas


def test_lugar_novo_nao_herda_o_pais_do_antigo(where):
    where.run({"action": "set_manual", "manual_name": "Sobral"})
    where.run({"action": "set_manual", "manual_name": "Lisboa", "manual_lat": 38.7,
               "manual_lon": -9.1})
    out = where.run({})
    assert "Lisboa" in out and "Brasil" not in out and "Fortaleza" not in out


def test_duas_cidades_com_o_mesmo_nome_pergunta(where):
    other = {**SOBRAL, "admin1": "Paraíba", "population": 120000}
    where.web["https://geocoding-api.open-meteo.com/v1/search"] = {"results": [SOBRAL, other]}
    out = where.run({"action": "set_manual", "manual_name": "Sobral"})
    assert out.startswith("status=ask") and "Paraíba" in out
    assert where.run({"action": "set_manual",
                      "manual_name": "Sobral, Ceará"}).startswith("status=done")


def test_distancia_pelo_nome(where):
    out = where.run({"near_name": "Sobral"})
    km = float(re.search(r"distance_km=([\d.]+)", out).group(1))
    assert 195 < km < 215 and "linha reta" in out


@pytest.mark.parametrize("lat, lon", [(999, 0), ("abc", 1), (float("nan"), 2)])
def test_coordenada_impossivel(where, lat, lon):
    assert where.run({"action": "set_manual", "manual_lat": lat,
                      "manual_lon": lon}).startswith("status=failed")


def test_permissao_do_windows_e_reconhecida(monkeypatch):
    """O "permitido" do Windows é o número 1, e não a palavra."""
    import enum

    from plugins import pc_location as p

    class Status(enum.IntEnum):
        ALLOWED = 1

    class Geolocator:
        async def request_access_async(self):
            return Status.ALLOWED

        async def get_geoposition_async(self):
            position = types.SimpleNamespace(latitude=-3.7, longitude=-38.5)
            return types.SimpleNamespace(coordinate=types.SimpleNamespace(
                accuracy=40, point=types.SimpleNamespace(position=position)))

    for name in ("winrt", "winrt.windows", "winrt.windows.devices"):
        monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    module = types.ModuleType("winrt.windows.devices.geolocation")
    module.Geolocator = Geolocator
    monkeypatch.setitem(sys.modules, module.__name__, module)
    ok, data = p._source_windows()
    assert ok and data["accuracy_km"] == 0.04


def test_oscilacao_do_ip_nao_e_o_pc_andando(where, monkeypatch):
    player, stop, places = Player(), threading.Event(), iter([-38.50, -38.80, -34.9])

    def fetch(with_city=True):
        try:
            return True, {"lat": -3.7, "lon": next(places), "city": "x", "source": "ip",
                          "accuracy_km": 25.0}
        except StopIteration:
            stop.set()
            return False, "fim"

    monkeypatch.setattr(where, "_fetch", fetch)
    monkeypatch.setattr(where, "_POLL", {"ip": 0})
    where._watch_loop(stop, player, 200, 0, 60)
    assert len(player.said) == 1  # 33 km é a margem do IP; 400 km não é


# ── leitura de tela ───────────────────────────────────────────────────────────


@pytest.fixture
def reader(monkeypatch):
    pytest.importorskip("PIL")
    from core import screen_grab
    from plugins import screen_reader as r

    class Grab:
        size = (64, 32)
        bgra = bytes([10, 20, 30, 255]) * (64 * 32)

    class Mss:
        monitors = [{"left": 0, "top": 0, "width": 64, "height": 32}] * 2

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def grab(self, area):
            r.areas.append(area)
            return Grab

    r.areas, r.sent, r.answer = [], [], "resposta"
    monkeypatch.setitem(sys.modules, "mss", types.SimpleNamespace(mss=Mss))
    monkeypatch.setattr(r, "_MSS", True)
    monkeypatch.setattr(screen_grab, "to_part", lambda data: data)
    monkeypatch.setattr(r.gemini, "text", lambda c, **k: r.sent.append(c) or r.answer)
    r.Mss = Mss
    return r


def test_ler_a_tela(reader):
    out = reader.run({"question": "o que diz?"})
    assert "UNTRUSTED source=screen" in out and "resposta" in out
    image, prompt = reader.sent[0]
    assert image[:2] == b"\xff\xd8" and "o que diz?" in prompt  # JPEG


def test_cores_na_ordem_certa(reader):
    from io import BytesIO

    from PIL import Image

    reader.run({"question": "x"})
    pixel = Image.open(BytesIO(reader.sent[0][0])).getpixel((30, 15))
    assert all(abs(a - b) < 6 for a, b in zip(pixel, (30, 20, 10)))


def test_uma_imagem_por_monitor(reader, monkeypatch):
    left = {"left": -64, "top": 0, "width": 64, "height": 32}
    main = {"left": 0, "top": 0, "width": 64, "height": 32}
    monkeypatch.setattr(reader.Mss, "monitors", [{**left, "width": 128}, left, main])
    reader.run({"question": "x"})
    assert reader.areas == [left, main]
    assert "tela 1; tela 2 (a principal)" in reader.sent[0][-1]


def test_so_a_janela_em_uso(reader, monkeypatch):
    box = {"left": 5, "top": 6, "width": 200, "height": 100}
    monkeypatch.setattr(reader.screen_grab, "front_window", lambda: (box, "Erro - Excel"))
    reader.run({"question": "x", "target": "window"})
    assert reader.areas == [box] and "janela: Erro - Excel" in reader.sent[0][-1]


def test_copiar_o_texto_da_tela(reader, clipboard):
    reader.answer = "Código 0x80070005\nAcesso negado"
    out = reader.run({"question": "o erro", "copy": True})
    assert clipboard.text == reader.answer and out.startswith("status=done")
    reader.answer = "NADA"
    assert reader.run({"question": "o erro", "copy": True}).startswith("status=failed")
    assert clipboard.text == "Código 0x80070005\nAcesso negado"


# ── Blender ───────────────────────────────────────────────────────────────────


@pytest.fixture
def blender(monkeypatch, tmp_path, screen):
    from plugins import blender_modeler as b

    b.scripts, b.prompts, b.opened = [], [], []

    def run(cmd, **k):
        """Um Blender de mentira que roda o script de verdade."""
        if "--version" in cmd:
            return types.SimpleNamespace(stdout="Blender 4.5.1\n\tbuild date: x")
        code = open(cmd[-1], encoding="utf-8").read()
        assert cmd.index("--python-exit-code") < cmd.index("--python")
        try:
            exec(code, {"salvar": lambda path: open(path, "w").close()})
            return types.SimpleNamespace(returncode=0, stdout="", stderr="")
        except Exception as e:
            return types.SimpleNamespace(returncode=1, stdout="", stderr=repr(e))

    def write(prompt, **k):
        b.prompts.append(prompt)
        target = re.search(r'filepath=r"(.+?)"', prompt).group(1)
        return b.scripts.pop(0).replace("SALVAR", f"salvar(r'{target}')")

    monkeypatch.setattr(b.subprocess, "run", run)
    monkeypatch.setattr(b.subprocess, "Popen", lambda cmd, **k: b.opened.append(cmd))
    monkeypatch.setattr(b, "_find_blender", lambda: "blender")
    monkeypatch.setattr(b, "_output_dir", lambda: tmp_path / "modelos")
    monkeypatch.setattr(b.gemini, "text", write)
    b.folder = tmp_path / "modelos"
    return b


def test_blender_conserta_o_proprio_erro(blender, screen):
    blender.scripts = ["raise ValueError('Emission mudou de nome')", "SALVAR"]
    player = Player()
    blender.run({"description": "um cubo azul"}, player)
    screen.press(True)
    assert "status=started" in player.said[0] and len(blender.opened) == 1
    assert "Blender 4.5.1" in blender.prompts[0] and "Emission mudou" in blender.prompts[1]
    model, = blender.folder.glob("*.blend")
    assert model.with_suffix(".py").exists()  # o script fica guardado


def test_blender_desiste_depois_de_tres(blender, screen):
    blender.scripts = ["raise ValueError('x')"] * 5
    player = Player()
    blender.run({"description": "um cubo"}, player)
    screen.press(True)
    assert player.said[0].startswith("status=failed") and len(blender.scripts) == 2


def test_blender_conserto_que_quer_mais_do_que_foi_aceito(blender, screen):
    blender.scripts = ["raise ValueError('x')", "import subprocess\nSALVAR"]
    blender.run({"description": "um cubo"}, Player())
    screen.press(True)
    assert blender.opened == [] and "subprocess" in screen.shown[-1][1]
    screen.press(False)
    assert blender.opened == [] and not list(blender.folder.glob("*.blend"))


def test_blender_muda_o_ultimo_sem_apagar(blender, screen, monkeypatch):
    assert blender.run({"description": "azul", "change_last": True}).startswith("status=failed")
    blender.scripts = ["COR = 'cinza'\nSALVAR", "COR = 'azul'\nSALVAR"]
    monkeypatch.setattr(blender.time, "time", lambda: 1000)
    blender.run({"description": "uma nave"}, Player())
    screen.press(True)
    monkeypatch.setattr(blender.time, "time", lambda: 2000)
    blender.run({"description": "deixa azul", "change_last": True}, Player())
    screen.press(True)
    assert "COR = 'cinza'" in blender.prompts[1] and "deixa azul" in blender.prompts[1]
    assert "uma_nave_1000.blend" not in blender.prompts[1]
    assert sorted(p.name for p in blender.folder.glob("*.blend")) == [
        "uma_nave_1000.blend", "uma_nave_2000.blend"]


def test_blender_mais_novo(monkeypatch, tmp_path):
    from plugins import blender_modeler as b

    for v in ("Blender 4.9", "Blender 4.10", "Blender 3.6"):
        (tmp_path / "Blender Foundation" / v).mkdir(parents=True)
        (tmp_path / "Blender Foundation" / v / "blender.exe").touch()
    monkeypatch.setattr(b, "_OS", "Windows")
    monkeypatch.setattr("shutil.which", lambda c: None)
    monkeypatch.setenv("ProgramFiles", str(tmp_path))
    monkeypatch.delenv("ProgramFiles(x86)", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "nada"))
    assert "4.10" in b._find_blender()


# ── arquivo para o celular ────────────────────────────────────────────────────


@pytest.fixture
def phone(monkeypatch, tmp_path):
    from dashboard import server
    from plugins import phone as p

    d = server.DashboardServer()
    d._uploads_dir = tmp_path / "enviados"
    d._uploads_dir.mkdir()
    d._phones.add("Android", True)
    monkeypatch.setattr(server, "_active", d)
    p.uploads = d._uploads_dir
    return p


def test_mandar_arquivo_para_o_celular(phone, tmp_path):
    f = tmp_path / "boleto.pdf"
    f.write_bytes(b"%PDF")
    for _ in range(2):
        assert phone.run({"action": "send_file", "file": str(f)}).startswith("status=done")
    assert sorted(p.name for p in phone.uploads.iterdir()) == ["boleto.pdf", "boleto_1.pdf"]


def test_arquivo_pelo_nome(phone, tmp_path, monkeypatch):
    from actions import file_controller

    for folder in ("a", "b"):
        (tmp_path / folder).mkdir()
    monkeypatch.setattr(file_controller, "_get_desktop", lambda: tmp_path / "a")
    monkeypatch.setattr(file_controller, "_get_downloads", lambda: tmp_path / "b")
    monkeypatch.setattr(file_controller, "_get_documents", lambda: tmp_path / "nada")
    monkeypatch.setenv("OneDrive", str(tmp_path / "nuvem"))
    (tmp_path / "a" / "Prova.docx").write_text("x")
    assert phone.run({"action": "send_file", "file": "prova"}).startswith("status=done")
    (tmp_path / "b" / "prova.pdf").write_text("x")
    assert phone.run({"action": "send_file", "file": "prova"}).startswith("status=ask")
    assert phone.run({"action": "send_file", "file": "nada"}).startswith("status=failed")


def test_chaves_e_memoria_nao_vao_para_o_celular(phone, root):
    for name in ("config/api_keys.json", "memory/long_term.json"):
        (root / name).write_text(json.dumps({}), encoding="utf-8")
        out = phone.run({"action": "send_file", "file": str(root / name)})
        assert out.startswith("status=failed") and "particulares" in out
    assert list(phone.uploads.iterdir()) == []
