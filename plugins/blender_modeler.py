"""
blender_modeler.py — Cria modelos 3D no Blender por comando de voz.

COMO FUNCIONA
    O usuário descreve o que quer (ex: "uma nave espacial com propulsores
    azuis"). O plugin envia esse pedido para o `core.gemini`, que escreve
    um script Python nativo usando a API `bpy` do Blender.
    O script é executado pelo Blender em modo headless (background). Ao final,
    o arquivo .blend gerado é aberto na tela. O script fica ao lado dele, com
    o mesmo nome, em output/blender/.

"AGORA DEIXA ELA VERMELHA"
    change_last=true manda ao modelo o último script e a mudança pedida, em
    vez de começar outro do zero. O modelo anterior não é apagado.

QUANDO O SCRIPT DÁ ERRO
    Sem --python-exit-code, o Blender termina com "sucesso" mesmo quando o
    script quebra no meio. Agora o erro aparece, volta para o modelo
    consertar, e o Blender tenta de novo, até 3 vezes.

POR QUE NÃO AUTOMATIZAR A UI
    Usar pyautogui no Blender seria frágil (depende da versão, do idioma
    da interface, da resolução da tela). Via `bpy`, temos controle
    absoluto.

SEGURANÇA
    O Blender não isola nada: o script roda com o seu usuário e poderia mexer
    em qualquer arquivo seu. Por isso ele espera o botão de confirmar, que
    avisa quando o código usa algo além da biblioteca do Blender. Um conserto
    que passe a usar algo que não estava no aviso para e pergunta de novo.
"""

from __future__ import annotations

import os
import platform
import re
import subprocess
import sys
import time
from pathlib import Path

from core import confirm, gemini
from core.outcome import failed, started, unverified

_OS = platform.system()
MAX_ATTEMPTS = 3

PLUGIN = {
    "name": "blender_modeler",
    "description": (
        "Cria objetos e modelos 3D no Blender descrevendo-os por voz. "
        "Use quando o usuário disser 'cria no blender uma...', 'modela uma...', "
        "'faz um objeto 3D de...'. O JARVIS gera o script, executa no Blender "
        "e abre o arquivo final. Para mudar o último modelo ('deixa ela azul', "
        "'aumenta as asas'), use change_last=true com só a mudança em "
        "description. NÃO use para animar, renderizar vídeos longos "
        "ou editar texturas complexas (apenas modelagem e materiais básicos)."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "description": {
                "type": "STRING",
                "description": (
                    "A descrição detalhada do modelo 3D. Quanto mais "
                    "específico (formas, cores, quantidade), melhor o resultado. "
                    "Ex: 'um robô futurista feito de cubos e cilindros, com "
                    "olhos vermelhos'."
                ),
            },
            "change_last": {
                "type": "BOOLEAN",
                "description": "Mudar o último modelo criado em vez de fazer outro.",
            },
        },
        "required": ["description"],
    },
    "behavior": "NON_BLOCKING",
    "scheduling": "WHEN_IDLE",
    "tier": "extra",
    "brief": "Modela objetos no Blender.",
}

# ─────────────────────────────────────────────────────────────────────────────
#  Descoberta do Executável do Blender
# ─────────────────────────────────────────────────────────────────────────────


def _find_blender() -> str | None:
    """Tenta achar o executável do Blender no PATH ou nas pastas padrão."""
    import shutil

    # 1. Tenta no PATH do sistema
    for cmd in ("blender", "Blender"):
        if shutil.which(cmd):
            return shutil.which(cmd)

    # 2. Tenta caminhos padrão por SO
    if _OS == "Windows":
        found = []
        for var in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
            root = Path(os.environ.get(var) or "C:/Program Files")
            found += root.glob("Blender Foundation/*/blender.exe")
            found += root.glob("Programs/Blender Foundation/*/blender.exe")
            found += root.glob("Steam/steamapps/common/Blender/blender.exe")
        if found:
            # A mais nova. Por número: em ordem de texto, "4.10" vem antes de "4.9".
            return str(max(found, key=lambda exe: [
                int(n) for n in re.findall(r"\d+", exe.parent.name)]))

    elif _OS == "Darwin":  # macOS
        exe = Path("/Applications/Blender.app/Contents/MacOS/Blender")
        if exe.exists():
            return str(exe)

    elif _OS == "Linux":
        for path in ("/usr/bin/blender", "/usr/local/bin/blender", "/snap/bin/blender"):
            if Path(path).exists():
                return path

    return None


# ─────────────────────────────────────────────────────────────────────────────
#  Geração do Script Python (bpy)
# ─────────────────────────────────────────────────────────────────────────────


def _version(blender_exe: str) -> str:
    """"4.5.1", ou "" se não der para saber. Os nomes da API mudam a cada versão."""
    try:
        text = subprocess.run(
            [blender_exe, "--version"], stdin=subprocess.DEVNULL, capture_output=True,
            encoding="utf-8", errors="replace", timeout=20).stdout
        found = re.search(r"Blender (\d+\.\d+(?:\.\d+)?)", text)
        return found.group(1) if found else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def _generate_blender_script(description: str, output_path: str, version: str = "",
                             last_script: str = "", error: str = "") -> str:
    """Pede ao Gemini para escrever o script bpy — do zero, a partir do último
    (`last_script` + a mudança) ou consertando um que deu `error`."""

    if error:
        job = (f"Este script deu erro no Blender. Devolva o script INTEIRO corrigido, "
               f"montando a mesma cena.\n\nCENA: {description}\n\nERRO:\n{error[-2500:]}"
               f"\n\nSCRIPT:\n{last_script}")
    elif last_script:
        job = (f"Mude a cena que este script monta. Devolva o script INTEIRO com a "
               f"mudança, mantendo todo o resto igual.\n\nMUDANÇA: {description}"
               f"\n\nSCRIPT:\n{last_script}")
    else:
        job = ("Escreva um script Python que monte a seguinte cena/objeto 3D:"
               f"\n\nDESCRIÇÃO: {description}")

    prompt = f"""Você é um especialista na API Python do Blender (bpy).
{job}

REGRAS ESTRITAS:
1. O script será executado no Blender {version or "3.x ou 4.x"}. Use só o que existe nessa versão.
2. Limpe a cena inicial completamente (delete todos os objetos padrão: Cube, Light, Camera).
3. Construa o objeto usando `bpy.ops.mesh.primitive_*` (cubos, cilindros, esferas) ou `bmesh`. NÃO use importação de arquivos externos.
4. Aplique materiais (Principled BSDF) com as cores solicitadas na descrição. Defina propriedades de Metalic e Roughness para ficar bonito.
5. Agrupe os objetos criados (se houver mais de um).
6. No final do script, adicione uma câmera e uma luz (Sun ou Area Light) para iluminar o objeto.
7. Salve o arquivo .blend no caminho EXATO fornecido: `bpy.ops.wm.save_as_mainfile(filepath=r"{output_path}")`.

NÃO escreva explicações, NÃO use blocos de código markdown (```python). Retorne APENAS o código Python puro que o Blender possa executar diretamente."""

    response = gemini.text(prompt, tier=gemini.SMART, timeout_ms=60_000)

    # Limpeza caso o modelo retorne as crases do markdown
    if response.startswith("```"):
        lines = response.splitlines()
        if lines[0].startswith("```"):
            lines = lines[1:]
        if lines[-1].startswith("```"):
            lines = lines[:-1]
        response = "\n".join(lines)

    return response.strip()


# ─────────────────────────────────────────────────────────────────────────────
#  run
# ─────────────────────────────────────────────────────────────────────────────


def run(parameters: dict, player=None, session_memory=None) -> str:
    description = str(parameters.get("description", "")).strip()
    if not description:
        return failed("blender_modeler", "Sem descrição do que modelar.")

    blender_exe = _find_blender()
    if not blender_exe:
        return failed(
            "blender_modeler",
            "Blender não encontrado. Instale o Blender ou adicione ao PATH do sistema.",
        )

    output_dir = _output_dir()
    output_dir.mkdir(parents=True, exist_ok=True)

    last = None
    if parameters.get("change_last") is True:
        # Só vale o script que tem um .blend ao lado: os outros não funcionaram.
        scripts = [p for p in output_dir.glob("*.py") if p.with_suffix(".blend").exists()]
        if not scripts:
            return failed("blender_modeler", "não há um modelo anterior para mudar")
        last = max(scripts, key=lambda p: p.stat().st_mtime)

    safe_name = (
        "".join(c for c in description[:20] if c.isalnum() or c == " ")
        .strip()
        .replace(" ", "_")
    ) if last is None else re.sub(r"_\d+$", "", last.stem)
    if not safe_name:
        safe_name = "modelo_jarvis"
    blend_file = str(output_dir / f"{safe_name}_{int(time.time())}.blend")

    # 1. Gera o script via Gemini
    _log(player, f"Escrevendo o script 3D para '{description}'...")
    version = _version(blender_exe)
    try:
        old_script = ""
        if last is not None:
            # Já com o caminho novo: se o modelo repetisse o antigo, o Blender
            # gravaria por cima do modelo que a pessoa quer manter.
            old_script = last.read_text(encoding="utf-8").replace(
                str(last.with_suffix(".blend")), blend_file)
        script_code = _generate_blender_script(description, blend_file, version, old_script)
    except Exception as e:
        return failed("blender_modeler", f"Gemini falhou ao gerar o script: {e}")
    if not script_code:
        return failed("blender_modeler", "o modelo não devolveu nenhum script")

    # 2. O script é código escrito pela IA e roda com o seu usuário: espera o
    #    botão, como qualquer outro código gerado.
    return _ask_to_run({
        "exe": blender_exe, "version": version, "script": script_code,
        "blend": blend_file, "description": description, "attempt": 1,
    }, player)


def _output_dir() -> Path:
    if getattr(sys, "frozen", False):
        base_dir = Path(sys.executable).parent
    else:
        base_dir = Path(__file__).resolve().parent.parent
    return base_dir / "output" / "blender"


def _log(player, text: str) -> None:
    if player:
        try:
            player.write_log(f"JARVIS: {text}")
        except Exception:
            pass


def _ask_to_run(job: dict, player) -> str:
    risky = _outside_blender(job["script"])
    job["allowed"] = set(risky)

    def _go() -> str:
        result = _build_and_fix(job, player)
        if player and hasattr(player, "request_say"):
            try:
                player.request_say(result)
            except Exception:
                pass
        return result

    return confirm.request(
        key="blender_modeler",
        title="Rodar no Blender o script que a IA escreveu",
        detail=f"Modelo: {job['description'][:120]}. "
        + (f"ATENÇÃO, usa {', '.join(risky[:6])}. " if risky
           else "Só usa a biblioteca do Blender. ")
        + f"{len(job['script'].splitlines())} linhas; se der erro, conserta e tenta "
        f"até {MAX_ATTEMPTS} vezes.",
        run=_go,
        seconds=180,
    )


def _build_and_fix(job: dict, player) -> str:
    """Só é chamado pelo botão. Roda e, se o script quebrar, conserta."""
    while True:
        result, error = _build(job["exe"], job["script"], job["blend"],
                               job["description"], player)
        if not error or job["attempt"] >= MAX_ATTEMPTS:
            return result
        job["attempt"] += 1
        _log(player, f"O script deu erro; consertando (tentativa {job['attempt']})...")
        try:
            fixed = _generate_blender_script(job["description"], job["blend"],
                                             job["version"], job["script"], error)
        except Exception as e:
            print(f"[blender_modeler] conserto falhou: {e}")
            return result
        if not fixed:
            return result
        job["script"] = fixed
        if set(_outside_blender(fixed)) - job["allowed"]:
            # O conserto quer algo que não estava no aviso que a pessoa aceitou.
            return _ask_to_run(job, player)


def _outside_blender(script: str) -> list[str]:
    """Módulos que um modelo 3D não precisa, para avisar na confirmação."""
    needed = {"bpy", "bmesh", "mathutils", "math", "random", "colorsys", "itertools"}
    found = re.findall(r"^\s*(?:import|from)\s+([A-Za-z_]\w*)", script, re.M)
    odd = [m for m in dict.fromkeys(found) if m not in needed]
    odd += [w for w in ("exec", "eval", "__import__", "open") if re.search(rf"(?<![\w.]){w}\s*\(", script)]
    return odd


def _build(
    blender_exe: str, script_code: str, blend_file: str, description: str, player
) -> tuple[str, str]:
    """(resposta, erro do script). O erro só vem quando consertar pode resolver."""
    script_file = Path(blend_file).with_suffix(".py")
    try:
        script_file.write_text(script_code, encoding="utf-8")
    except OSError as e:
        return failed("blender_modeler", f"Falha ao salvar o script: {e}"), ""

    # 3. Executa o Blender em background
    if player:
        try:
            player.write_log(
                "JARVIS: Iniciando o Blender em background para criar o modelo..."
            )
        except Exception:
            pass

    try:
        # --background: roda sem interface
        # --python-exit-code vem ANTES de --python: sem ele, um erro no meio do
        # script ainda terminaria como sucesso
        result = subprocess.run(
            [blender_exe, "--background", "--python-exit-code", "1",
             "--python", str(script_file)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",  # o padrão do Windows quebra com um acento na saída
            errors="replace",
            timeout=120,
        )

        if result.returncode != 0:
            # Loga o erro do Blender para debug
            error = (result.stderr or result.stdout or "").strip()
            print(f"[blender_modeler] Erro no Blender:\n{error}")
            return failed(
                "blender_modeler",
                "O Blender encontrou um erro ao executar o script de modelagem.",
                detail=error[-200:],  # Pega o finalzinho do erro
            ), error or "o Blender terminou com erro, sem dizer qual"

    except subprocess.TimeoutExpired:
        return failed(
            "blender_modeler", "O Blender demorou mais de 2 minutos e foi abortado."
        ), ""
    except Exception as e:
        return failed("blender_modeler", f"Falha ao executar o Blender: {e}"), ""

    if not os.path.exists(blend_file):
        return failed(
            "blender_modeler",
            "O Blender terminou, mas o arquivo .blend não foi encontrado. O script pode ter falhado silenciosamente.",
        ), f'o script terminou sem salvar o arquivo em r"{blend_file}"'

    # 4. Abre o arquivo final, com o mesmo Blender que o criou: abrir pelo tipo de
    #    arquivo falha quando .blend não está associado a nada
    _log(player, "Modelo criado! Abrindo o Blender...")
    try:
        subprocess.Popen([blender_exe, blend_file], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError as e:
        return unverified("blender_modeler", f"o modelo foi criado, mas não abriu: {e}",
                          file=blend_file), ""

    return started(
        "blender_modeler",
        model=description[:50],
        note="O Blender foi aberto com o seu modelo",
    ), ""
