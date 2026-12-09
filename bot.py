#!/usr/bin/env python3
"""Vagas-bot: vigia vagas de estágio em TI (RJ ou remoto) sem parar e avisa por Gmail.

Fontes: Gupy, LinkedIn (busca pública), Vagas.com, InfoJobs, Remotar e
repositórios de vagas no GitHub. Cada vaga nova que passa no filtro recebe uma
nota de 0 a 100 conforme o currículo, e o e-mail diz qual currículo mandar.

Uso:
  python3 bot.py            # roda para sempre
  python3 bot.py --once     # uma rodada só (teste)
  python3 bot.py --dry-run  # uma rodada, mostra no terminal, não manda e-mail nem salva
  python3 bot.py --test-email
"""
from __future__ import annotations

import html
import json
import logging
import os
import random
import re
import smtplib
import sqlite3
import sys
import time
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from urllib.parse import quote, urljoin

import requests
from bs4 import BeautifulSoup

BASE = Path(__file__).resolve().parent
DB_PATH = BASE / "vagas.db"
CONFIG_PATH = BASE / "config.env"

UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")

# Intervalos (segundos). LinkedIn bloqueia (429) se for rápido demais.
CYCLE_SECONDS = 3 * 60          # confere as fontes rápidas a cada ~3 min
SLOW_SOURCES = {"LinkedIn": 4 * 60, "GitHub": 15 * 60, "Mais Empregos": 10 * 60, "Casa do Dev": 6 * 60}
JANELA_HORAS = 24               # só avisa vaga publicada nas últimas 24 h

log = logging.getLogger("vagas")


# --------------------------------------------------------------------------- #
# Modelo e utilidades
# --------------------------------------------------------------------------- #
@dataclass
class Vaga:
    source: str
    uid: str
    title: str
    company: str = ""
    location: str = ""
    remote: bool = False
    url: str = ""
    published: str = ""
    text: str = ""          # descrição/trecho, quando a fonte entrega
    pcd: bool = False
    score: int = 0
    curriculo: str = ""
    motivos: list[str] = field(default_factory=list)

    @property
    def key(self) -> str:
        return f"{self.source}:{self.uid}"


def norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "")
    return "".join(c for c in s if not unicodedata.combining(c)).lower()


def clean(s: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(s or "")).strip()


SESSION = requests.Session()
SESSION.headers.update({"User-Agent": UA, "Accept-Language": "pt-BR,pt;q=0.9"})


def get(url: str, **kw) -> requests.Response:
    r = SESSION.get(url, timeout=25, **kw)
    if r.status_code == 429:
        raise RuntimeError("429 (limite de acessos)")
    r.raise_for_status()
    return r


# --------------------------------------------------------------------------- #
# Filtros: estágio + TI + (RJ ou remoto)
# --------------------------------------------------------------------------- #
RE_ESTAGIO = re.compile(r"estagi|estagio|\bintern\b|internship|\bestag\b")
RE_TI = re.compile(
    r"\bti\b|\bt\.i\b|tecnologia|informatica|suporte|help ?desk|service ?desk|infra"
    r"|desenvolvedor|desenvolvimento (de |em )?(software|sistemas?|web|aplica|mobile|apps?|jogos|games|solucoes"
    r"|produtos? digita|front|back|full|ti\b|python|java|\.net|ia\b|inteligencia)|\bdev\b|devops|software|programa(dor|cao)|\bsistemas?\b|\bdados\b|\bdata\b"
    r"|\bredes\b|cloud|nuvem|python|java\b|rust|linux|banco de dados|\bsql\b|seguranca da informacao"
    r"|ciberseguranca|cyber|\bqa\b|qualidade de software|\btestes?\b|computacao|\bweb\b|front.?end"
    r"|back.?end|full.?stack|\bbi\b|analytics|automacao|\bia\b|inteligencia artificial|\bsre\b"
    r"|it support|engenharia de software|ciencia da computacao|\btech\b|\bredes de computadores"
    r"|telecom|\bnoc\b|\bsoc\b|machine learning|aprendizado de maquina|\bml\b|\bllm|deep learning|visao computacional"
    r"|\baws\b|azure|\bgcp\b|google cloud|\bsap\b|\berp\b|\bcrm\b|salesforce|totvs|protheus|\bux\b|\bui\b|ui/ux|ux/ui"
    r"|produto digital|produtos digitais|\brpa\b|low.?code|no.?code|\.net\b|c#|node|react|angular|vue\b|javascript"
    r"|typescript|\bphp\b|golang|\bgo\b|kotlin|flutter|android|\bios\b|mobile|\bapps?\b|games?\b|jogos digitais"
    r"|robotica|\biot\b|eletronica|hardware|firmware|embarcad|\bgis\b|geoprocessamento|governanca de ti|\bitil\b"
    r"|seguranca cibernetica|pentest|blockchain|\bweb3|kubernetes|docker|\bapi\b|\betl\b|big data|databricks|analise de dados"
    r"|inovacao digital|transformacao digital|tecnico de informatica|microinformatica|field service|\bdba\b|\bscrum\b|agil"
)
RE_TI_FORTE = re.compile(r"tecnologia da informacao|\bsuporte tecnico|desenvolvimento de software"
                         r"|ciencia da computacao|sistemas de informacao|programacao|infraestrutura de ti"
                         r"|engenharia da computacao|analise e desenvolvimento de sistemas|\bpython\b|\bsql\b"
                         r"|inteligencia artificial|desenvolvedor|ciencia de dados|redes de computadores")
# Títulos de outras áreas que esbarram em palavra de TI ("desenvolvimento de embalagens",
# "redes sociais", "testes de alimentos"...). Só derruba se o título não tiver TI de verdade.
RE_NAO_TI = re.compile(
    r"embalage|redes sociais|social media|marketing|alimento|obras\b|engenharia (civil|mecanica|quimica|eletrica|de producao)"
    r"|juridic|direito|contab|recursos humanos|\brh\b|vendas|comercial|logistic|compras|nutri|enfermag|farmac"
    r"|pedagog|arquitetura e urbanismo|investimento|financ|administrativ|produto (de )?consumo|laboratorio"
    r"|\bcivil\b|eletrica predial|negocios|\bpr\b|imprensa|jornalis|design grafico|moda\b")
RE_TI_TITULO = re.compile(
    r"\bti\b|\bt\.i\b|tecnologia da informacao|software|sistemas de informacao|programa(dor|cao)|desenvolvedor"
    r"|\bdev\b|devops|python|java\b|\bsql\b|\bdados\b|\bdata\b|suporte tecnico|help ?desk|service ?desk"
    r"|infraestrutura de ti|cloud|ciencia da computacao|front.?end|back.?end|full.?stack|\bqa\b|ciberseguranca|cyber|\bia\b|inteligencia artificial"
    r"|machine learning|\bredes de computadores|telecom|\bnoc\b|\bsoc\b|cloud|\baws\b|azure|\bux\b|digital\b|\bbi\b")
RE_AREA_OUTRA = re.compile(r"administrativ|financ|contab|comercial|vendas|recursos humanos|\brh\b|marketing|juridic")
RE_TI_TITULO_FORTE = re.compile(
    r"\bti\b|\bt\.i\b|tecnologia|informatica|software|sistemas|programa(dor|cao)|desenvolv|\bdev\b|devops"
    r"|python|java\b|\bsql\b|suporte tecnico|help ?desk|service ?desk|infraestrutura|cloud|computacao"
    r"|front.?end|back.?end|full.?stack|\bqa\b|ciberseguranca|cyber|\bia\b|inteligencia artificial"
    r"|machine learning|\bredes\b|telecom|\bnoc\b|\bsoc\b|\baws\b|azure|ciencia de dados|engenharia de dados")
# Coisas que não interessam mesmo tendo palavra de TI
RE_FORA = re.compile(r"\bsenior\b|\bpleno\b|\bsr\b|\bpl\b|coordenador|gerente|especialista|\bhead\b|\bcto\b")

RJ_CIDADES = ["rio de janeiro", "mesquita", "nova iguacu", "nilopolis", "duque de caxias",
              "sao joao de meriti", "belford roxo", "queimados", "niteroi", "sao goncalo",
              "japeri", "seropedica", "itaguai", "mage", "guapimirim", "marica", "itaborai"]
BAIXADA = ["mesquita", "nova iguacu", "nilopolis", "sao joao de meriti", "belford roxo",
           "duque de caxias", "queimados"]
RE_REMOTO = re.compile(r"remot|home ?office|anywhere|100% ?online|teletrabalho")


def no_rj(loc: str) -> bool:
    n = norm(loc)
    return bool(re.search(r"\brj\b", n)) or any(c in n for c in RJ_CIDADES)


BRT = timezone(timedelta(hours=-3))


def quando(v: Vaga) -> tuple[datetime | None, bool]:
    """Data de publicação em datetime + se o site só deu o dia (sem hora)."""
    p = (v.published or "").strip()
    if not p:
        return None, False
    agora = datetime.now(timezone.utc)
    n = norm(p)
    try:
        if re.match(r"\d{4}-\d{2}-\d{2}T", p):
            d = datetime.fromisoformat(p.replace("Z", "+00:00"))
            return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)), False
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", p):            # só a data (LinkedIn, Mais Empregos)
            return datetime.fromisoformat(p).replace(hour=12, tzinfo=BRT), True
        if re.match(r"\d{4}/\d{2}/\d{2} \d{2}:\d{2}", p):    # InfoJobs (hora de Brasília)
            return datetime.strptime(p[:16], "%Y/%m/%d %H:%M").replace(tzinfo=BRT), False
        if re.fullmatch(r"\d{2}/\d{2}/\d{4}", p):
            return datetime.strptime(p, "%d/%m/%Y").replace(hour=12, tzinfo=BRT), True
    except ValueError:
        return None, False
    m = re.search(r"(\d+)\s*(minuto|hora|dia|semana|mes)", n)
    if m:
        k = {"minuto": 1 / 60, "hora": 1, "dia": 24, "semana": 168, "mes": 720}[m.group(2)]
        return agora - timedelta(hours=int(m.group(1)) * k), m.group(2) in ("dia", "semana", "mes")
    if "hoje" in n or "agora" in n:
        return agora, True
    if "ontem" in n:
        return agora - timedelta(hours=24), True
    return None, False


def recente(v: Vaga) -> bool:
    d, so_dia = quando(v)
    if d is None:
        return True          # site não informou: na dúvida avisa (cada vaga só é avisada uma vez)
    v.published = d.isoformat()
    folga = 12 if so_dia else 0
    return datetime.now(timezone.utc) - d <= timedelta(hours=JANELA_HORAS + folga)


def passa_filtro(v: Vaga) -> bool:
    t = norm(v.title)
    if not RE_ESTAGIO.search(t):
        return False
    if RE_FORA.search(t):
        return False
    if not RE_TI.search(t):
        # título genérico ("Estágio", "Estágio em Desenvolvimento", "Estágio em Inovação"): decide pela descrição
        generico = re.fullmatch(r"\W*(programa de )?(estagio|estagiario|estagiaria)\W*(a\W*)?(em |de |na |no )?"
                                r"(desenvolvimento|inovacao|projetos|operacoes|engenharia|processos)?\W*\d*\W*", t)
        if not (generico and RE_TI_FORTE.search(norm(v.text[:3000]))):
            return False
    if RE_NAO_TI.search(t) and not RE_TI_TITULO.search(t):
        return False
    # "Estágio Administrativo (foco em dados)": dados/data/digital/BI no título não bastam
    if RE_AREA_OUTRA.search(t) and not RE_TI_TITULO_FORTE.search(t):
        return False
    if not recente(v):
        return False
    remoto = v.remote or bool(RE_REMOTO.search(norm(v.location + " " + v.title)))
    v.remote = remoto
    return remoto or no_rj(v.location)


# --------------------------------------------------------------------------- #
# Nota pelo currículo (perfis tirados dos 3 currículos)
# --------------------------------------------------------------------------- #
PERFIS = {
    "Suporte": {
        "arquivo": "curriculo_Suporte.pdf",
        "palavras": {"suporte": 25, "help desk": 25, "helpdesk": 25, "service desk": 25,
                     "infraestrutura": 20, "infra": 15, "redes": 15, "rede": 8, "linux": 15,
                     "atendimento": 8, "hardware": 8, "windows": 5, "noc": 10, "monitoramento": 10,
                     "seguranca da informacao": 8, "ti": 6, "tecnologia": 4},
    },
    "DevOps": {
        "arquivo": "curriculo_DevOps.pdf",
        "palavras": {"devops": 30, "cloud": 20, "nuvem": 15, "sre": 20, "desenvolv": 15,
                     "software": 12, "python": 20, "rust": 20, "back": 12, "api": 12,
                     "docker": 15, "linux": 10, "programa": 10, "java": 8, "full": 6,
                     "automacao": 10, "git": 6, "fastapi": 15, "web": 5},
    },
    "Dados": {
        "arquivo": "curriculo_Dados.pdf",
        "palavras": {"dados": 25, "data": 20, "sql": 20, "bi": 15, "analytics": 15,
                     "power bi": 15, "implantacao": 20, "consultoria": 20, "processos": 12,
                     "sistemas": 10, "inteligencia artificial": 15, "ia": 10, "python": 10,
                     "banco de dados": 15, "erp": 10, "documentacao": 8},
    },
}


def pontuar(v: Vaga) -> None:
    titulo = norm(v.title)
    corpo = norm(v.text[:4000])
    melhor, melhor_pts, motivos_m = "Suporte", -1, []
    for nome, p in PERFIS.items():
        pts, mot = 0, []
        for w, peso in p["palavras"].items():
            rx = re.compile(r"\b" + re.escape(w))
            if rx.search(titulo):
                pts += peso * 2
                mot.append(w)
            elif rx.search(corpo):
                pts += peso
                mot.append(w)
        if pts > melhor_pts:
            melhor, melhor_pts, motivos_m = nome, pts, mot
    nota = min(70, melhor_pts)
    extras = []
    loc = norm(v.location)
    if any(c in loc for c in BAIXADA):
        nota += 15; extras.append("perto de casa (Baixada)")
    elif v.remote:
        nota += 12; extras.append("remoto")
    elif no_rj(v.location):
        nota += 8; extras.append("no RJ")
    if v.pcd or re.search(r"\bpcd\b|pessoa com deficiencia|exclusiva para pcd", corpo + " " + titulo):
        nota += 10; extras.append("aceita/afirmativa PCD")
    v.score = max(5, min(100, nota))
    v.curriculo = melhor
    v.motivos = motivos_m[:6] + extras


# --------------------------------------------------------------------------- #
# Fontes
# --------------------------------------------------------------------------- #
def src_gupy() -> list[Vaga]:
    termos = ["estagio ti", "estagio tecnologia", "estagio suporte", "estagio desenvolvimento",
              "estagio dados", "estagio infraestrutura", "estagiario ti", "estagio sistemas",
              "estagio programacao", "estagio software", "estagio redes", "estagio cloud",
              "estagio devops", "estagio seguranca da informacao", "estagio help desk",
              "estagio qa", "estagio python", "estagio ciencia da computacao", "estagio rio de janeiro",
              "estagio remoto", "estagio inteligencia artificial", "estagio machine learning",
              "estagio telecom", "estagio ux", "estagio sap", "estagio front end", "estagio back end",
              "estagio mobile", "estagio noc", "estagio ciberseguranca", "estagio engenharia de dados"]
    out = []
    for t in termos:
        r = get(f"https://portal.gupy.io/job-search/term={quote(t)}")
        m = re.search(r'id="__NEXT_DATA__"[^>]*>(.*?)</script>', r.text, re.S)
        if not m:
            continue
        jobs = json.loads(m.group(1))["props"]["pageProps"].get("initialJobList", {}).get("data", [])
        for j in jobs:
            loc = ", ".join(x for x in (j.get("city"), j.get("state")) if x)
            out.append(Vaga(
                source="Gupy", uid=str(j["id"]), title=clean(j.get("name")),
                company=clean(j.get("careerPageName")), location=loc or "—",
                remote=j.get("workplaceType") == "remote", url=j.get("jobUrl", ""),
                published=j.get("publishedDate", ""),
                text=clean(BeautifulSoup(j.get("description") or "", "html.parser").get_text(" ")),
                pcd=bool(j.get("disabilities"))))
        time.sleep(1.5)
    return out


_LI_POS = 0


def src_linkedin() -> list[Vaga]:
    buscas = [
        ("estagio ti", "Rio de Janeiro, Brazil", ""),
        ("estagio desenvolvimento", "Rio de Janeiro, Brazil", ""),
        ("estagio suporte", "Rio de Janeiro, Brazil", ""),
        ("estagio dados", "Rio de Janeiro, Brazil", ""),
        ("estagio infraestrutura", "Rio de Janeiro, Brazil", ""),
        ("estagio programacao", "Rio de Janeiro, Brazil", ""),
        ("estagiario", "Rio de Janeiro, Brazil", ""),
        ("estagio ti", "Brazil", "2"),            # f_WT=2 → remoto
        ("estagio desenvolvimento", "Brazil", "2"),
        ("estagio suporte", "Brazil", "2"),
        ("estagio dados", "Brazil", "2"),
        ("intern software", "Brazil", "2"),
        ("estagio redes", "Rio de Janeiro, Brazil", ""),
        ("estagio seguranca da informacao", "Rio de Janeiro, Brazil", ""),
        ("estagio inteligencia artificial", "Rio de Janeiro, Brazil", ""),
        ("estagio tecnologia", "Rio de Janeiro, Brazil", ""),
        ("estagio inteligencia artificial", "Brazil", "2"),
        ("estagio cloud", "Brazil", "2"),
    ]
    global _LI_POS
    lote = [buscas[(_LI_POS + i) % len(buscas)] for i in range(6)]
    _LI_POS = (_LI_POS + 6) % len(buscas)
    out, falhas = [], 0
    for kw, loc, wt in lote:
        url = ("https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"
               f"?keywords={quote(kw)}&location={quote(loc)}&f_TPR=r86400&sortBy=DD&start=0")
        if wt:
            url += f"&f_WT={wt}"
        page = None
        for tentativa in range(4):
            try:
                page = get(url).text
                break
            except RuntimeError:          # 429 isolado: espera um pouco e repete
                time.sleep(random.uniform(8, 15) * (tentativa + 1))
        if page is None:
            falhas += 1
            continue
        soup = BeautifulSoup(page, "html.parser")
        for card in soup.select("div.base-search-card"):
            urn = card.get("data-entity-urn", "")
            jid = urn.rsplit(":", 1)[-1]
            a = card.select_one("a.base-card__full-link")
            title = card.select_one(".base-search-card__title")
            comp = card.select_one(".base-search-card__subtitle")
            place = card.select_one(".job-search-card__location")
            when = card.select_one("time")
            if not (jid and title):
                continue
            out.append(Vaga(
                source="LinkedIn", uid=jid, title=clean(title.get_text()),
                company=clean(comp.get_text()) if comp else "",
                location=clean(place.get_text()) if place else loc,
                remote=bool(wt), url=f"https://www.linkedin.com/jobs/view/{jid}/",
                published=when.get("datetime", "") if when else ""))
        time.sleep(random.uniform(4, 8))
    if falhas == len(lote):
        raise RuntimeError("429 (limite de acessos) em todas as buscas")
    return out


def src_vagas_com() -> list[Vaga]:
    slugs = ["vagas-de-estagio-ti", "vagas-de-estagio-informatica", "vagas-de-estagio-tecnologia",
             "vagas-de-estagio-suporte-tecnico", "vagas-de-estagio-desenvolvimento",
             "vagas-de-estagio-rio-de-janeiro", "vagas-de-estagio-programacao",
             "vagas-de-estagio-sistemas", "vagas-de-estagio-dados", "vagas-de-estagio-redes",
             "vagas-de-estagio-home-office", "vagas-de-estagio-infraestrutura"]
    out = []
    for s in slugs:
        soup = BeautifulSoup(get(f"https://www.vagas.com.br/{s}?ordenar_por=mais_recentes").text,
                             "html.parser")
        for li in soup.select("li.vaga"):
            a = li.select_one("a.link-detalhes-vaga")
            if not a:
                continue
            comp = li.select_one(".emprVaga")
            local = li.select_one(".vaga-local")
            data = li.select_one(".data-publicacao")
            desc = li.select_one(".detalhes")
            out.append(Vaga(
                source="Vagas.com", uid=a.get("data-id-vaga", a.get("href", "")),
                title=clean(a.get("title") or a.get_text()),
                company=clean(comp.get_text()) if comp else "",
                location=clean(local.get_text()) if local else "",
                url=urljoin("https://www.vagas.com.br", a.get("href", "")),
                published=clean(data.get_text()) if data else "",
                text=clean(desc.get_text()) if desc else ""))
        time.sleep(1.5)
    return out


def src_infojobs() -> list[Vaga]:
    urls = [
        "https://www.infojobs.com.br/vagas-de-emprego-estagio+ti-em-rio-janeiro,-rj.aspx",
        "https://www.infojobs.com.br/vagas-de-emprego-estagio+tecnologia-em-rio-janeiro,-rj.aspx",
        "https://www.infojobs.com.br/vagas-de-emprego-estagio+informatica-em-rio-janeiro,-rj.aspx",
        "https://www.infojobs.com.br/vagas-de-emprego-estagio+ti+home+office.aspx",
        "https://www.infojobs.com.br/vagas-de-emprego-estagio+suporte-em-rio-janeiro,-rj.aspx",
        "https://www.infojobs.com.br/vagas-de-emprego-estagio+desenvolvimento-em-rio-janeiro,-rj.aspx",
        "https://www.infojobs.com.br/vagas-de-emprego-estagio+sistemas-em-rio-janeiro,-rj.aspx",
        "https://www.infojobs.com.br/vagas-de-emprego-estagio+dados-em-rio-janeiro,-rj.aspx",
        "https://www.infojobs.com.br/vagas-de-emprego-estagio+programacao+home+office.aspx",
    ]
    out = []
    for u in urls:
        soup = BeautifulSoup(get(u).text, "html.parser")
        for card in soup.select("div.js_vacancyLoad[data-id]"):
            title = card.select_one(".js_vacancyTitle")
            if not title:
                continue
            comp = card.select_one('a[href*="/empresa-"]')
            loc = ""
            for d in card.select("div.mb-8"):
                t = clean(d.get_text())
                if re.search(r" - [A-Z]{2}\b", t):
                    loc = t.split(",")[0]
                    break
            info = clean(card.get_text(" "))
            date = card.select_one(".js_date")
            out.append(Vaga(
                source="InfoJobs", uid=card["data-id"], title=clean(title.get_text()),
                company=clean(comp.get_text()) if comp else "", location=loc,
                remote=bool(RE_REMOTO.search(norm(info))),
                url=urljoin("https://www.infojobs.com.br", card.get("data-href", "")),
                published=date.get("data-value", "") if date else "", text=info))
        time.sleep(1.5)
    return out


def src_remotar() -> list[Vaga]:
    out = []
    for t in ["estagio", "estagiario", "intern"]:
        data = get(f"https://api.remotar.com.br/jobs?search={quote(t)}").json().get("data", [])
        for j in data:
            comp = j.get("company") or {}
            out.append(Vaga(
                source="Remotar", uid=str(j["id"]), title=clean(j.get("title")),
                company=clean(j.get("companyDisplayName") or comp.get("name", "")),
                location="Remoto", remote=True,
                url=f"https://remotar.com.br/job/{j['id']}",
                published=j.get("createdAt", ""),
                text=clean(BeautifulSoup((j.get("subtitle") or "") + " " + (j.get("description") or ""),
                                         "html.parser").get_text(" "))))
        time.sleep(1)
    return out


def src_github() -> list[Vaga]:
    repos = ["backend-br/vagas", "frontendbr/vagas", "react-brasil/vagas", "qa-brasil/vagas",
             "devopsbr/vagas", "phpdevbr/vagas", "androiddevbr/vagas"]
    out = []
    for repo in repos:
        try:
            items = get(f"https://api.github.com/repos/{repo}/issues?state=open&per_page=50&sort=created").json()
        except Exception as e:
            log.debug("github %s: %s", repo, e)
            continue
        for i in items if isinstance(items, list) else []:
            if "pull_request" in i:
                continue
            title = clean(i.get("title"))
            labels = " ".join(l.get("name", "") for l in i.get("labels", []))
            m = re.match(r"\s*\[([^\]]+)\]", title)
            loc = m.group(1) if m else ""
            out.append(Vaga(
                source="GitHub", uid=f"{repo}#{i['number']}", title=title,
                company=repo.split("/")[0], location=loc + " " + labels,
                url=i.get("html_url", ""), published=i.get("created_at", ""),
                text=labels + " " + (i.get("body") or "")[:3000]))
        time.sleep(1)
    return out


def src_mais_empregos() -> list[Vaga]:
    # O site é quase todo de SP; o filtro deixa passar só as remotas.
    out = []
    for q in ["q=estagio", "area=tecnologia", "q=estagio+remoto", "q=estagio+ti"]:
        soup = BeautifulSoup(get(f"https://maisempregos.com.br/vagas?{q}").text,
                             "html.parser")
        for li in soup.select("li.job-item"):
            a = li.select_one(".board-item-title a")
            if not a:
                continue
            tags = " ".join(t.get_text() for t in li.select(".job-tag"))
            emp = li.select_one(".job-employer")
            city = li.select_one(".job-city")
            t = li.select_one("time")
            out.append(Vaga(
                source="Mais Empregos", uid=a["href"].rsplit("-", 1)[-1], title=clean(a.get_text()),
                company=clean(emp.get_text()) if emp else "",
                location=clean(city.get_text()) if city else "",
                remote=bool(RE_REMOTO.search(norm(tags))),
                url=urljoin("https://maisempregos.com.br", a["href"]),
                published=t.get("datetime", "") if t else "", text=tags))
        time.sleep(1.5)
    return out


_CASADEV_CACHE: dict[str, Vaga] = {}


def _ldjson(h: str) -> list[dict]:
    out = []
    for m in re.findall(r'<script type="application/ld\+json"[^>]*>(.*?)</script>', h, re.S):
        try:
            out.append(json.loads(m))
        except ValueError:
            pass
    return out


def src_casadev() -> list[Vaga]:
    """casado.dev: a lista não filtra por estágio, então lê as páginas mais recentes,
    pega só os títulos de estágio e abre cada vaga (uma vez) para ver data e local."""
    listas = [f"https://casado.dev/vagas?tipo={t}&page={n}" for t in ("junior", "remoto") for n in (1, 2, 3)]
    listas += [f"https://casado.dev/vagas?page={n}" for n in (1, 2)]
    achados: dict[str, str] = {}
    for u in listas:
        for d in _ldjson(get(u).text):
            if d.get("@type") == "ItemList":
                for it in d.get("itemListElement", []):
                    if RE_ESTAGIO.search(norm(it.get("name", ""))):
                        achados[it["url"]] = clean(it["name"])
        time.sleep(1.5)
    out = []
    for url, nome in achados.items():
        if url not in _CASADEV_CACHE:
            jp = next((d for d in _ldjson(get(url).text) if d.get("@type") == "JobPosting"), {})
            addr = ((jp.get("jobLocation") or {}).get("address") or {}) if isinstance(jp.get("jobLocation"), dict) else {}
            loc = ", ".join(x for x in (addr.get("addressLocality"), addr.get("addressRegion")) if x)
            _CASADEV_CACHE[url] = Vaga(
                source="Casa do Dev", uid=url.rsplit("/", 1)[-1], title=clean(jp.get("title") or nome),
                company=clean((jp.get("hiringOrganization") or {}).get("name", "")),
                location=loc, remote=jp.get("jobLocationType") == "TELECOMMUTE", url=url,
                published=jp.get("datePosted", ""),
                text=clean(BeautifulSoup(jp.get("description") or "", "html.parser").get_text(" ")))
            time.sleep(1)
        v = _CASADEV_CACHE[url]
        out.append(Vaga(**{k: getattr(v, k) for k in ("source", "uid", "title", "company", "location",
                                                       "remote", "url", "published", "text")}))
    return out


_DATA_REAL: dict[str, str] = {}


def confirmar_data(v: Vaga) -> bool:
    """Para fontes cuja lista mostra a data de renovação (Vagas.com), abre a vaga uma vez e
    usa o datePosted real. Devolve False se a vaga for velha."""
    if v.source != "Vagas.com":
        return True
    if v.url not in _DATA_REAL:
        jp = next((d for d in _ldjson(get(v.url).text) if d.get("@type") == "JobPosting"), {})
        _DATA_REAL[v.url] = str(jp.get("datePosted") or "")[:10]
        time.sleep(1)
    if not _DATA_REAL[v.url]:
        return True
    v.published = _DATA_REAL[v.url]
    return recente(v)


_REMOTO_REAL: dict[str, bool] = {}
RE_LOCAL_GENERICO = re.compile(r"^\W*(brasil|brazil|america latina|latin america|latam)?\W*$")


def confirmar_remoto(v: Vaga) -> bool:
    """O filtro "remoto" do LinkedIn deixa passar vaga presencial (ex.: Recife).
    Abre a vaga e só mantém "remoto" se a descrição disser isso. Devolve False se a vaga
    não for remota de verdade e também não for no RJ."""
    if v.source != "LinkedIn" or not v.remote or RE_REMOTO.search(norm(v.location + " " + v.title)):
        return True
    if v.url not in _REMOTO_REAL:
        soup = BeautifulSoup(get(v.url).text, "html.parser")
        desc = soup.select_one(".description__text") or soup.select_one(".show-more-less-html__markup")
        txt = norm(desc.get_text(" ", strip=True)) if desc else ""
        if not v.text and desc:
            v.text = clean(desc.get_text(" "))
        if not txt:
            _REMOTO_REAL[v.url] = bool(RE_LOCAL_GENERICO.match(norm(v.location)))
        else:
            _REMOTO_REAL[v.url] = bool(RE_REMOTO.search(txt)) and not re.search(r"hibrid|hybrid", txt)
        time.sleep(1)
    v.remote = _REMOTO_REAL[v.url]
    return v.remote or no_rj(v.location)


SOURCES = {
    "Gupy": src_gupy,
    "LinkedIn": src_linkedin,
    "Vagas.com": src_vagas_com,
    "InfoJobs": src_infojobs,
    "Remotar": src_remotar,
    "GitHub": src_github,
    "Mais Empregos": src_mais_empregos,
    "Casa do Dev": src_casadev,
}


# --------------------------------------------------------------------------- #
# Banco (o que já foi visto) e e-mail
# --------------------------------------------------------------------------- #
def db() -> sqlite3.Connection:
    con = sqlite3.connect(DB_PATH)
    con.execute("""CREATE TABLE IF NOT EXISTS vistas(
        key TEXT PRIMARY KEY, source TEXT, title TEXT, company TEXT, location TEXT,
        url TEXT, score INTEGER, curriculo TEXT, first_seen TEXT, notified INTEGER)""")
    con.execute("CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT)")
    return con


def load_config() -> dict:
    cfg = {}
    if CONFIG_PATH.exists():
        for line in CONFIG_PATH.read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                cfg[k.strip()] = v.strip().strip('"').strip("'")
    cfg.update({k: v for k, v in os.environ.items() if k.startswith("VAGAS_") or k.startswith("GMAIL_")})
    return cfg


def send_email(cfg: dict, subject: str, html_body: str, text_body: str) -> None:
    user = cfg.get("GMAIL_USER")
    pw = cfg.get("GMAIL_APP_PASSWORD", "").replace(" ", "")
    to = cfg.get("NOTIFY_TO") or user
    if not (user and pw):
        raise RuntimeError("Falta GMAIL_USER / GMAIL_APP_PASSWORD em config.env")
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = f"Vagas-bot <{user}>"
    msg["To"] = to
    msg.set_content(text_body)
    msg.add_alternative(html_body, subtype="html")
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as s:
        s.login(user, pw)
        s.send_message(msg)


def cor(score: int) -> str:
    return "#1b8a3a" if score >= 60 else "#c98a00" if score >= 35 else "#777"


def montar_email(vagas: list[Vaga], titulo: str) -> tuple[str, str]:
    vagas = sorted(vagas, key=lambda v: -v.score)
    linhas_txt, cards = [], []
    for v in vagas:
        onde = ("🏠 Remoto" if v.remote else "📍 " + (v.location or "?"))
        d, so_dia = quando(v)
        if d is None:
            idade = "data não informada"
        elif so_dia:
            idade = "postada " + ("hoje" if d.astimezone(BRT).date() == datetime.now(BRT).date() else "ontem")
        else:
            mins = int((datetime.now(timezone.utc) - d).total_seconds() // 60)
            idade = f"postada há {mins} min" if mins < 60 else f"postada há {mins // 60} h"
        onde += " · ⏱️ " + idade
        linhas_txt.append(f"[{v.score}] {v.title} — {v.company} ({onde}) [{v.source}]\n"
                          f"    Currículo: {v.curriculo} | {v.url}")
        motivos = ", ".join(v.motivos) or "—"
        cards.append(f"""
<tr><td style="padding:12px 14px;border-bottom:1px solid #eee;font-family:Arial,sans-serif">
  <div style="font-size:16px;font-weight:bold"><a href="{html.escape(v.url)}" style="color:#1a56db;text-decoration:none">{html.escape(v.title)}</a></div>
  <div style="color:#333;margin:3px 0">{html.escape(v.company or '—')} · {html.escape(onde)} · <span style="color:#888">{html.escape(v.source)}</span></div>
  <div style="margin-top:4px"><span style="background:{cor(v.score)};color:#fff;border-radius:10px;padding:2px 8px;font-size:12px">compatibilidade {v.score}</span>
  &nbsp;<b>Use o currículo:</b> {html.escape(v.curriculo)} <span style="color:#888;font-size:12px">({html.escape(PERFIS[v.curriculo]['arquivo'])})</span></div>
  <div style="color:#666;font-size:12px;margin-top:3px">Por quê: {html.escape(motivos)}</div>
</td></tr>""")
    agora = datetime.now().strftime("%d/%m %H:%M")
    html_body = f"""<html><body style="margin:0;background:#f5f5f5">
<table width="100%" cellpadding="0" cellspacing="0" style="max-width:680px;margin:auto;background:#fff">
<tr><td style="background:#1a56db;color:#fff;padding:14px;font-family:Arial,sans-serif;font-size:18px">
{html.escape(titulo)}<div style="font-size:12px;opacity:.85">{agora} · estágio em TI · RJ ou remoto · ordenado por compatibilidade</div></td></tr>
{''.join(cards)}
<tr><td style="padding:10px;color:#999;font-size:11px;font-family:Arial,sans-serif">Vagas-bot rodando no seu PC (~/vagas-bot). Candidate-se rápido: vaga nova costuma lotar nas primeiras horas.</td></tr>
</table></body></html>"""
    return html_body, "\n".join(linhas_txt)


# --------------------------------------------------------------------------- #
# Laço principal
# --------------------------------------------------------------------------- #
def rodada(con, cfg, last_run: dict, dry: bool, force_all: bool) -> list[Vaga]:
    novas: list[Vaga] = []
    erros = json.loads((con.execute("SELECT v FROM meta WHERE k='erros'").fetchone() or ["{}"])[0])
    for nome, fn in SOURCES.items():
        intervalo = SLOW_SOURCES.get(nome, 0)
        if not force_all and time.time() - last_run.get(nome, 0) < intervalo:
            continue
        last_run[nome] = time.time()
        try:
            achadas = fn()
            erros[nome] = 0
        except Exception as e:
            erros[nome] = erros.get(nome, 0) + 1
            log.warning("%s falhou (%dx seguidas): %s", nome, erros[nome], e)
            if nome == "LinkedIn":
                last_run[nome] = time.time() + 10 * 60   # todas as buscas deram 429: espera mais
            if erros[nome] == 10 and not dry:
                try:
                    send_email(cfg, f"⚠️ Vagas-bot: {nome} falhando",
                               f"<p>A fonte <b>{nome}</b> falhou 10 vezes seguidas: {html.escape(str(e))}</p>"
                               "<p>As outras fontes continuam funcionando.</p>", f"{nome} falhando: {e}")
                except Exception as e2:
                    log.error("não consegui avisar por e-mail: %s", e2)
            continue
        ok = [v for v in achadas if passa_filtro(v)]
        log.info("%-9s %3d lidas, %3d estágio TI RJ/remoto", nome, len(achadas), len(ok))
        for v in ok:
            if con.execute("SELECT 1 FROM vistas WHERE key=?", (v.key,)).fetchone():
                continue
            if any(n.key == v.key for n in novas):
                continue
            try:
                if not confirmar_data(v):
                    log.info("ignorada (vaga antiga renovada): %s — %s", v.title, v.published)
                    continue
            except Exception as e:
                log.warning("não consegui conferir a data de %s: %s", v.url, e)
            try:
                if not confirmar_remoto(v):
                    log.info("ignorada (não é remota de verdade): %s — %s", v.title, v.location)
                    continue
            except Exception as e:
                log.warning("não consegui conferir se %s é remota: %s", v.url, e)
                if not (RE_LOCAL_GENERICO.match(norm(v.location)) or no_rj(v.location)):
                    continue
            pontuar(v)
            novas.append(v)
    if not dry:
        con.execute("INSERT OR REPLACE INTO meta VALUES('erros',?)", (json.dumps(erros),))
        con.commit()
    return novas


def guardar(con, vagas: list[Vaga], notified: bool) -> None:
    agora = datetime.now(timezone.utc).isoformat()
    con.executemany("INSERT OR IGNORE INTO vistas VALUES(?,?,?,?,?,?,?,?,?,?)",
                    [(v.key, v.source, v.title, v.company, v.location, v.url, v.score,
                      v.curriculo, agora, int(notified)) for v in vagas])
    con.commit()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        datefmt="%d/%m %H:%M:%S")
    args = set(sys.argv[1:])
    cfg = load_config()
    min_score = int(cfg.get("MIN_SCORE", "0"))

    if "--test-email" in args:
        send_email(cfg, "✅ Vagas-bot: teste", "<p>O e-mail do Vagas-bot está funcionando.</p>",
                   "O e-mail do Vagas-bot está funcionando.")
        print("E-mail de teste enviado.")
        return

    dry = "--dry-run" in args
    once = "--once" in args or dry
    con = db()
    primeira = con.execute("SELECT COUNT(*) FROM vistas").fetchone()[0] == 0
    last_run: dict = {}

    while True:
        inicio = time.time()
        try:
            novas = rodada(con, cfg, last_run, dry, force_all=primeira or once)
            enviar = [v for v in novas if v.score >= min_score]
            if dry:
                _, txt = montar_email(novas, "")
                print(txt or "(nenhuma vaga nova)")
                return
            if enviar:
                if primeira:
                    titulo = f"🗂️ Vagas-bot ligado: {len(enviar)} vagas de estágio TI abertas agora"
                else:
                    titulo = f"🚨 {len(enviar)} vaga(s) nova(s) de estágio TI" + (
                        f" — {enviar[0].title[:50]}" if len(enviar) == 1 else "")
                corpo_html, corpo_txt = montar_email(enviar[:60], titulo)
                send_email(cfg, titulo, corpo_html, corpo_txt)
                log.info("e-mail enviado com %d vaga(s)", len(enviar))
            guardar(con, novas, notified=True)
            primeira = False
        except Exception as e:
            # e-mail fora do ar, internet caiu etc.: não guarda, tenta de novo na próxima
            log.error("rodada falhou: %s", e)
        if once:
            return
        espera = max(30, CYCLE_SECONDS - (time.time() - inicio)) + random.uniform(0, 60)
        time.sleep(espera)


if __name__ == "__main__":
    main()
