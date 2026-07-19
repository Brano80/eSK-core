# Governance — what is public, what is not, and why

eSK is a digital twin of the Slovak economic and financial system, built from
official public registers. It is an independent research project, not affiliated
with any state body. This
document states the boundary between the open core and the private layer, the
reason for it, and the rules that bind contributions. It exists because the
honest answer to *"why isn't the data here too?"* is itself a design decision,
not an omission.

## The boundary

**Public (this repository, Apache-2.0):**
- register connectors and their raw-payload ledgers' logic
- the data-quality gates (amount gate, provenance, confidence)
- entity and person **resolution logic**
- the canonical schema (`schema/*.sql`)
- the query layer — GraphAnswer contract, tools, MCP shim, plain-language crew
- the test suite and its fixtures

**Private (not published):**
- the resolved database and all raw register archives
- the derived signals (state-contract dependence, conflict-of-interest and
  foreign-ownership flags, rankings)
- **all person-level data** — named beneficial owners, dates of birth, resolved
  person entities
- project strategy and internal notes

## Why the data layer is not public

Running these connectors produces a structured database of **named natural
persons** (beneficial owners, with dates of birth and public-official flags).
That makes the operator a data controller under the GDPR **even when nothing is
published**. The project's position:

- The **research phase** proceeds under legitimate interest, with data
  minimisation, provenance, and confidence-scored (never asserted) identity.
- **Publication of person-level data is gated** on a completed Data Protection
  Impact Assessment and legal review. Until that is done, no person-level data —
  and no derived person-level signal — is published, sold, or shipped in this
  repository.
- Consequently the fixtures here use **synthetic natural persons**. The payload
  *shape* is real (that is what the tests need); the people are not.

Publishing the method while withholding the person-level data is deliberate: it
lets anyone verify, criticise and reuse *how* the model works without the project
becoming a channel for republishing personal data.

## Rules that bind contributions

1. **Never commit real personal data** — no names, dates of birth or addresses of
   natural persons in code, fixtures, tests or docs. Use synthetic persons.
2. **Never commit register archives or a database.** The `.gitignore` enforces
   the common cases; the burden is still on the contributor.
3. **Gates are not optional.** A change that lets an ungated or unprovenanced
   figure reach a caller will not be merged.
4. **Draw no conclusions.** No feature may present a signal as a conclusion about
   a party, or as a score of a named person. Signals are review items with
   evidence, and the evidence travels with them.
5. **Ordinal stays ordinal.** Do not relabel contract-value metrics as payment
   shares.

## Licensing

Code in this repository is **Apache-2.0**. That is deliberate: the value of the
project is the resolved graph, the gates and the evidence trails — not the source
— so the source should be maximally reusable, including by public bodies and
other countries adapting it.

Register **data** is governed by each register's own terms, not by this licence.
RPO data is CC-BY-4.0 (ŠÚ SR) and requires attribution on reuse.

## Security and responsible disclosure

If you find a vulnerability, or a way the pipeline could leak personal data,
please report it **privately** — use GitHub's private vulnerability reporting on
this repository rather than opening a public issue.

## Contact

Use this repository's issue tracker for questions and reports.
