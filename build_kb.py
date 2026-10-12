"""
build_kb.py — reproducible build of the canonical DDI knowledge base.

Deterministic, offline. Reads the committed source inputs in src/ (the frozen
facts fetched once from DDInter / RxNorm / RxClass / CIEL, plus the clinician
curation decisions) and assembles out/ddi_knowledge_base.json — the normalized
knowledge base. No network access; the one-time acquisition of src/ is separate.

Pipeline:
  1. DDInter facts        src/drugs.jsonl, src/interactions.jsonl, src/ddi_mechanisms.json
  2. RxNorm normalization src/rxnorm.jsonl (name -> base RxCUI)
  3. canonicalize to IN   src/ingredient_cache.jsonl, src/rxnorm_names.jsonl
  4. clinician curation   src/curation.json (separations, remaps, gaps)
  5. CIEL bridge          src/ciel_crosswalk.json (ingredient-level match)
  6. ATC                  src/atc_cache.jsonl (pre-derived from RxNorm, level-5)
  6b. brand names         src/brand_names.jsonl (RxNorm BN concepts per ingredient; issue #5)
  6c. international names src/international_names.json (curated INN/BAN names per ingredient; issue #8)
  6d. abbreviations      src/clinical_abbreviations.json (curated clinical abbreviations per ingredient)
  7. drug-disease rows    src/disease_interactions.jsonl (DDInter's drug-disease table)
  8. derived tier         condition-mediated chains inferred from step 7 (query_kb.py's matcher)

Usage: python3 build_kb.py [--check]   (--check verifies against the committed file)
"""
import json, os, re, sys

S = "src/"
def jsonl(p):
    return [json.loads(l) for l in open(p)]

rxn = {r["ddinter_id"]: r for r in jsonl(S + "rxnorm.jsonl")}
ing = {r["rxcui"]: r["ingredients"] for r in jsonl(S + "ingredient_cache.jsonl")}
rxnames = {r["rxcui"]: r["name"] for r in jsonl(S + "rxnorm_names.jsonl")}
atc = {r["rxcui"]: r["atc"] for r in jsonl(S + "atc_cache.jsonl")}
if not os.path.exists(S + "brand_names.jsonl"):
    print("BUILD FAILED: src/brand_names.jsonl missing; run fetch_brand_names.py")
    sys.exit(1)
brands = {r["rxcui"]: r["brand_names"] for r in jsonl(S + "brand_names.jsonl")}
# 6c. Curated, not fetched: RxNorm carries no international (INN/BAN) name where it differs from the US one, and
# the CIEL synonyms that do carry them also carry ordinary words ("Pain Reliever", "Non-Aspirin"), so they are
# listed by hand and checked against the built drugs below (issue #8).
intl_doc = json.load(open(S + "international_names.json"))
intl = {e["rxcui"]: e["international_names"] for e in intl_doc["entries"]}
# 6d. Curated likewise: clinicians write TDF, 3TC, INH; no source carries them as names of the drug alone.
abbr_doc = json.load(open(S + "clinical_abbreviations.json"))
abbr = {e["rxcui"]: e["abbreviations"] for e in abbr_doc["entries"]}
curation = {o["id"]: o for o in json.load(open(S + "curation.json"))["overrides"]}
drugs_raw = jsonl(S + "drugs.jsonl")
interactions = [json.loads(l) for l in open(S + "interactions.jsonl")]
mech_src = {g["group_id"]: g for g in json.load(open(S + "ddi_mechanisms.json"))["groups"]}

# --- 3. canonicalize base RxCUI to its RxNorm single-ingredient (IN) concept ---
def ings(rx):
    return ing.get(rx, [rx]) if rx else []
def norm(s):
    s = (s or "").lower(); s = re.sub(r"\([^)]*\)", "", s)
    s = re.sub(r"\b(sodium|hydrochloride|sulfate|calcium|potassium|acetate|citrate|salt)\b", "", s)
    return re.sub(r"\s+", " ", s).strip()
def canonicalize(did, name):
    base = rxn.get(did, {}).get("rxcui")
    if not base:
        return None, None
    ig = ings(base)
    if ig == [base]:
        return base, rxn[did].get("rxnorm_name")
    if len(ig) == 1:
        return ig[0], rxnames.get(ig[0]) or rxn[did].get("rxnorm_name")
    dn = norm(name); cand = [(i, rxnames.get(i)) for i in ig]
    ex = [i for i, nm in cand if nm and norm(nm) == dn]
    sub = [i for i, nm in cand if nm and norm(nm) and norm(nm) in dn]
    if len(ex) == 1:
        return ex[0], rxnames.get(ex[0])
    if len(sub) == 1:
        return sub[0], rxnames.get(sub[0])
    return base, rxn[did].get("rxnorm_name")

# --- 5. CIEL ingredient-level index (concept ingredient set -> concept) ---
xw = json.load(open(S + "ciel_crosswalk.json"))["crosswalk"]
ing_to_ciel = {}
for c in xw:
    cset = set()
    for rx in c["rxcuis"]:
        cset |= set(ings(rx))
    entry = {"code": c["ciel_code"], "uuid": c.get("ciel_uuid"), "name": c["name"]}
    for i in cset:
        ing_to_ciel.setdefault(i, []).append(entry)
def ciel_for(rx):
    seen, out = set(), []
    for i in ings(rx):
        for e in ing_to_ciel.get(i, []):
            if e["code"] not in seen:
                seen.add(e["code"]); out.append(e)
    return sorted(out, key=lambda e: e["code"])

# --- assemble drugs ---
drugs = []
for d in drugs_raw:
    did, name = d["id"], d["name"]
    rx, rxname = canonicalize(did, name)
    if did in curation:
        rx, rxname = curation[did]["rxcui"], curation[did]["rxnorm_name"]
    drugs.append({
        "id": did, "name": name, "rxcui": rx, "rxnorm_name": rxname,
        "drugbank_id": d.get("drugbank_id"),
        "atc": atc.get(rx, []) if rx else [],
        "brand_names": brands.get(rx, []) if rx else [],
        "international_names": intl.get(rx, []) if rx else [],
        "abbreviations": abbr.get(rx, []) if rx else [],
        "ciel": ciel_for(rx),
    })

# Missing fetch results are not the same as a source explicitly returning no data.
# A new ingredient mapping must bring both enrichment caches with it (issue #6).
for filename, cache in (("atc_cache.jsonl", atc), ("brand_names.jsonl", brands)):
    missing = sorted({d["rxcui"] for d in drugs if d["rxcui"] and d["rxcui"] not in cache})
    if missing:
        print(f"BUILD FAILED: src/{filename} missing ingredient RxCUIs: {missing}")
        print("  Fetch the missing entries; an explicit empty list is valid when the source returns no data.")
        sys.exit(1)

# --- invariant: ATC codes must be RxNorm level-5 substance codes (7 chars, e.g. C09AA03) ---
# The chartsearchai validator's same-drug skip and order matcher key on level-5 codes; a level-4
# subgroup (5 chars, e.g. C09AA) silently breaks them (false duplicate-therapy on the patient's
# own drug). Fail the build here so a regression in derive_atc.py can never ship in the KB.
bad_atc = sorted({c for d in drugs for c in d["atc"] if len(c) != 7})
if bad_atc:
    print("BUILD FAILED: ATC codes must be level-5 (7 chars); found non-level-5:", bad_atc[:10])
    print("  Re-run derive_atc.py (uses RxNorm propName=ATC), not the level-4 RxClass endpoint.")
    sys.exit(1)

# --- invariant: every international name is the curated entry's own and no other drug's (issue #8) ---
# An entry whose RxCUI or name matches no built drug is a typo or a drifted canonicalization; a name that is
# already any drug's alias (DDInter name, RxNorm name, brand, CIEL concept name) is either redundant or, worse,
# a second drug the name would put in play. Either fails the build rather than shipping.
def names_of(d):
    return ({d["name"].lower(), (d["rxnorm_name"] or "").lower()} | {b.lower() for b in d["brand_names"]}
            | {c["name"].lower() for c in d["ciel"] if c["name"]})
by_rx = {}
for d in drugs:
    by_rx.setdefault(d["rxcui"], []).append(d)
alias_owner = {}
for d in drugs:
    for n in names_of(d):
        alias_owner.setdefault(n, set()).add(d["id"])
bad_intl = []
for e in intl_doc["entries"]:
    rows = by_rx.get(e["rxcui"], [])
    if not rows or any((r["rxnorm_name"] or "").lower() != e["rxnorm_name"].lower() for r in rows):
        bad_intl.append(f'{e["rxcui"]} {e["rxnorm_name"]}: matches no built drug of that RxCUI and name')
    for n in e["international_names"]:
        if n.lower() in alias_owner:
            bad_intl.append(f'{n}: already an alias of {sorted(alias_owner[n.lower()])}')
if bad_intl:
    print("BUILD FAILED: src/international_names.json:", "; ".join(bad_intl))
    sys.exit(1)
# --- invariant: every abbreviation is the curated entry's own and no other drug's, nor an international name ---
for d in drugs:
    for n in d["international_names"]:
        alias_owner.setdefault(n.lower(), set()).add(d["id"])
bad_abbr = []
for e in abbr_doc["entries"]:
    rows = by_rx.get(e["rxcui"], [])
    if not rows or any((r["rxnorm_name"] or "").lower() != e["rxnorm_name"].lower() for r in rows):
        bad_abbr.append(f'{e["rxcui"]} {e["rxnorm_name"]}: matches no built drug of that RxCUI and name')
    for n in e["abbreviations"]:
        if n.lower() in alias_owner:
            bad_abbr.append(f'{n}: already an alias of {sorted(alias_owner[n.lower()])}')
if bad_abbr:
    print("BUILD FAILED: src/clinical_abbreviations.json:", "; ".join(bad_abbr))
    sys.exit(1)

# --- mechanisms: used groups only, stored once ---
used = {row[3] for row in interactions}
mechanisms = {gid: {"text": mech_src[gid]["mechanism"], "categories": mech_src[gid]["mechanism_categories"]}
              for gid in sorted(used, key=lambda x: int(x)) if gid in mech_src}

# --- 7. drug-disease rows: DDInter's drug-disease table, one row per (drug, condition) ---
# The description and references are interned once in disease_notes, because DDInter reuses a
# class-level paragraph across every drug in the class (the NRTI hepatotoxicity text appears under
# didanosine, stavudine, zalcitabine, ...). This table is what lets a consumer derive a
# condition-mediated finding for a pair DDInter rates "Unknown" as a drug-drug row (stavudine +
# metformin via lactic acidosis).
if not os.path.exists(S + "disease_interactions.jsonl"):
    print("BUILD FAILED: src/disease_interactions.jsonl missing; run fetch_disease_interactions.py")
    sys.exit(1)
SEVERITIES = {"Major", "Moderate", "Minor", "Unknown"}
drug_ids = {d["id"] for d in drugs}
disease_notes, note_ids, disease_rows = {}, {}, []
for rec in jsonl(S + "disease_interactions.jsonl"):
    if rec["ddinter_id"] not in drug_ids:
        continue
    for r in rec["rows"]:
        key = (r["text"], tuple(r["references"]))
        nid = note_ids.get(key)
        if nid is None:
            nid = note_ids[key] = str(len(note_ids) + 1)
            disease_notes[nid] = {"text": r["text"], "references": r["references"]}
        disease_rows.append([rec["ddinter_id"], r["disease"], r["severity"], nid])
bad_sev = sorted({row[2] for row in disease_rows} - SEVERITIES)
if bad_sev:
    print("BUILD FAILED: drug-disease rows carry a severity outside the DDInter scale:", bad_sev)
    sys.exit(1)

# --- 8. derived tier: one drug's text says it causes a condition another drug is rated for ---
# An inference over the drug-disease rows (stavudine's "Liver Diseases" text: lactic acidosis is
# associated with NRTIs; metformin is rated Major for "Acidosis, Lactic"), kept in its own table so it
# can never be mistaken for a DDInter pairwise rating. The matcher is query_kb.py's, imported rather
# than copied, so the shipped table and the query tool cannot disagree. One row per directional chain
# (cause drug, rated drug, condition); a drug rated twice for one condition contributes its most
# severe row, and a drug whose several rows name the condition contributes its most severe.
from query_kb import condition_terms, names_as_caused, RANK
drug_pos = {d["id"]: i for i, d in enumerate(drugs)}
most_severe = {}                                   # (drug, condition) -> (severity, note)
for did, cond, sev, nid in disease_rows:
    if (did, cond) not in most_severe or RANK[sev] < RANK[most_severe[(did, cond)][0]]:
        most_severe[(did, cond)] = (sev, nid)
rated_for = {}                                     # condition -> [(drug, severity, note)]
for (did, cond), (sev, nid) in most_severe.items():
    rated_for.setdefault(cond, []).append((did, sev, nid))
derived, seen = [], set()
for did, cond, sev, nid in sorted(disease_rows, key=lambda r: (drug_pos[r[0]], RANK[r[2]], r[1])):
    text, own = disease_notes[nid]["text"], condition_terms(cond)
    for c2, targets in rated_for.items():
        if c2 == cond or (condition_terms(c2) & own) or not names_as_caused(text, c2):
            continue
        for b, bsev, bnid in targets:
            if b != did and (did, b, c2) not in seen:
                seen.add((did, b, c2))
                derived.append([did, cond, sev, nid, b, c2, bsev, bnid])
derived.sort(key=lambda r: (drug_pos[r[0]], drug_pos[r[4]], r[5]))

kb = {
    "metadata": {
        "schema_version": "1.5",
        "title": "OpenMRS DDI knowledge base (normalized)",
        "source": {"name": "DDInter 2.0", "url": "https://ddinter2.scbdd.com/",
                   "tables": "drug-drug interactions; drug-disease interactions",
                   "normalization": "RxNorm (NLM)", "bridge": "CIEL v2026-07-20"},
        "shape": {"drugs": len(drugs), "mechanisms": len(mechanisms), "interactions": len(interactions),
                  "disease_notes": len(disease_notes), "disease_interactions": len(disease_rows),
                  "derived_interactions": len(derived)},
        "format": {"interactions": "[drug_a_id, drug_b_id, severity, group_id]",
                   "disease_interactions": "[drug_id, condition, severity, note_id]",
                   "derived_interactions": "[cause_drug_id, cause_condition, cause_severity, cause_note_id, "
                                           "rated_drug_id, condition, rated_severity, rated_note_id]",
                   "derived_note": "An inference tier, not DDInter ratings: a causal sentence in the cause drug's "
                                   "drug-disease text names the condition the rated drug is rated for. Label it as "
                                   "derived wherever it is shown.",
                   "note": "Reproducible build from src/ via build_kb.py; clinician decisions in src/curation.json."},
    },
    "mechanisms": mechanisms,
    "drugs": drugs,
    "interactions": interactions,
    "disease_notes": disease_notes,
    "disease_interactions": disease_rows,
    "derived_interactions": derived,
}

if "--check" in sys.argv:
    cur = json.load(open("out/ddi_knowledge_base.json"))
    ok = True
    for key in ("drugs", "mechanisms", "interactions", "disease_notes", "disease_interactions", "derived_interactions"):
        if kb[key] != cur.get(key):
            ok = False
            if key == "drugs":
                diff = [d["id"] for d, c in zip(kb["drugs"], cur["drugs"]) if d != c]
                print(f"MISMATCH in drugs: {len(diff)} differ, e.g. {diff[:10]}")
            else:
                print(f"MISMATCH in {key}")
    print("VERIFY:", "reproduces the committed KB exactly" if ok else "DIFFERENCES FOUND")
    sys.exit(0 if ok else 1)

json.dump(kb, open("out/ddi_knowledge_base.json", "w"), ensure_ascii=False)

# CIEL reverse index: patient CIEL concept UUID -> KB drug(s)
ciel_index = {}
for d in drugs:
    for e in d["ciel"]:
        idx = ciel_index.setdefault(e["uuid"], {"ciel_code": e["code"], "ciel_name": e["name"], "drugs": []})
        idx["drugs"].append({"ddinter_id": d["id"], "rxcui": d["rxcui"], "name": d["name"]})
json.dump({"metadata": {"description": "Reverse lookup for module use: CIEL concept UUID -> DDInter KB drug(s).",
                        "source": "CIEL v2026-07-20 + DDInter 2.0", "count": len(ciel_index)},
           "index": ciel_index}, open("out/ciel_index.json", "w"), ensure_ascii=False)

by_id = {d["id"]: d for d in drugs}
sample = [{"drug_a": {"id": a, "name": by_id[a]["name"], "rxcui": by_id[a]["rxcui"]},
           "drug_b": {"id": b, "name": by_id[b]["name"], "rxcui": by_id[b]["rxcui"]},
           "severity": s, "mechanism": mechanisms.get(g, {}).get("text"), "group_id": g}
          for a, b, s, g in interactions[:8]]
json.dump({"note": "Illustrative reconstructed rows from ddi_knowledge_base.json.", "interactions": sample},
          open("out/sample.json", "w"), ensure_ascii=False, indent=2)
print(f"built out/ddi_knowledge_base.json  drugs {len(drugs)} | mechanisms {len(mechanisms)} | interactions {len(interactions)}"
      f" | disease rows {len(disease_rows)} ({len(disease_notes)} notes) | derived chains {len(derived)}")
