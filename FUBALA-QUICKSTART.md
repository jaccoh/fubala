# Fubala gebruiken in een project — quickstart voor een nieuwe AI-sessie

Fubala draait op **http://localhost:8000** (UI + API; repo:
de root van deze checkout). Starten:
`cd backend && uv run python -m app`. `FUBALA_HOST`/`FUBALA_PORT` in
`backend/.env` bepalen de bind (ook voor self-update-herstarts).

**Eerst inloggen.** Een nieuwe installatie start met inloggen aan; localhost
heeft zelf geen rechten. Het eerste token komt uit het eenmalige secret
`FUBALA_OWNER_BOOTSTRAP`: volg de stappen in
[docs/INSTALL.md](docs/INSTALL.md#first-sign-in). Nieuw staat `run_executor` op
`pod`; zonder cluster zet je die op `in_process`, anders wachten runs. Een
bestaande database houdt haar instellingen.

## Het model in één alinea

Fubala is een kanban-bord waar AI-stories door een pijplijn gaan:
spec → AI-review → **spec-gate (mens)** → coder (geïsoleerde git-worktree)
→ verify (test-suite in de worktree, met fix-rondes) → AI-code-review →
**code-gate (mens)** → merge naar main. Jij bent de gates; de rest loopt
vanzelf. Per story een **kind** (code | info | prep — het kind bepaalt wat de
gate beoordeelt).

## Jouw project erop zetten

1. **Project aanmaken**: UI → Projects → Browse… naar je repo-map. Fubala's
   coder werkt in een worktree van jouw repo.
2. **Verify-command per project** (optioneel maar aan te raden): het commando
   dat na het coderen in de worktree draait, bijv.
   `cd backend && uv run pytest -q -n auto --maxprocesses=4`. Gefaalde verify
   blokkeert de merge.
3. **Context-bestanden**: `AGENTS.md` / `HANDOVER.md` in de repo-root worden
   automatisch in de spec/coder-prompts geïnjecteerd — zet hier je
   afspraken, testcommando's en conventions.
4. **Delivery-modus** (optioneel): `merge` (default) merged de story-branch
   in de root-checkout van het project. `push` duwt de branch
   `fubala/<story-id>` naar de `origin`-remote en raakt de checkout nooit
   aan — handig als de main branch beschermd is of als jij zelf in de map
   werkt. Vul daarnaast alle vier de PR-velden in (API-base, `owner/name`
   repo, base-branch en een pad naar een token-bestand) en goedkeuren opent
   meteen een Gitea-pull-request. Zet je één veld leeg, dan is het alleen
   pushen. Let op: in `push`-modus start de server zichzelf niet opnieuw op
   (self-update staat uit), en de token wordt alleen op het moment van
   goedkeuren uit het bestand gelezen — nooit opgeslagen of gelogd.
5. **Post-merge check** (optioneel, voor projecten zonder CI): twee PR's die elk groen zijn, kunnen samen rood zijn op de default branch.
   - **Instellingen.** `post_merge_command` is het commando dat na het landen op de head van de default branch draait. Leeg betekent uit, en de check draait nooit bij `merge_train`. `post_merge_on_red` is `alert` (default) of `pause_landing`.
   - **Waar het draait.** In een losse checkout `.fubala-worktrees/postmerge-<project id>`, of in een worker pod als `run_executor` `verify` of `pod` is. De run gebruikt één `test_slots`-slot en `verify_timeout`. Hij commit, pusht of verplaatst nooit iets.
   - **Wanneer het draait.** Eén run per project tegelijk, voor alle stories met `post_merge_state` `pending` of `red`. Na een rode run wordt de head elke 60 s bekeken, en een nieuwe head krijgt een nieuwe run.
   - **Wat je ziet.** Het resultaat staat in `post_merge` van `GET /api/v1/projects/{id}`, en elke story krijgt een note. Een rode run geeft per story een `post_merge_red`-event in `wait_for_events`.
   - **`pause_landing`.** Dit houdt alleen Fubala's eigen merges tegen:
     - Bij push+PR blijven stories in `landing` staan.
     - Bij merge-delivery geeft approve een 409.
     - Een merge door een mens of een andere job gaat gewoon door.
     - Er komt geen automatische revert en geen fix-story.
   - **Pauze opheffen.** Elke groene run heft de pauze op. Je kunt ook `POST /api/v1/projects/{id}/landing/resume` aanroepen met `by` en `reason` (MCP `resume_project_landing`).
   - **Herstart.** Een run die door een herstart is onderbroken, wordt `interrupted`. De volgende tick start een nieuwe run.

## Stories aanmaken (de belangrijke regels)

- **Klein en opsombaar**: een story met concrete AC's haalt de gate in één
  keer; "sweep"/"maak het beter"-stories verlammen de coder. Groot werk =
  prep-story die kinderen voorstelt, of zelf opsplitsen.
- **Modelkeuze**: `zai-plan/glm-4.7` voor volwaardig werk;
  `zai-plan/glm-4.7-flash` voor kleine begrensde wijzigingen (goedkoop, snel,
  bewezen capabel — niet voor grote architectuur); `claude-max/...` voor
  het zwaarste werk.
- **Kind meenemen**: `info` voor documenten/onderzoek (geen worktree,
  verify = n.v.t.), `prep` voor opsplitsvoorstellen, `code` (default) voor
  het gewone werk.

## Werken via de API/MCP (voor agent-sessies)

MCP-server: `/mcp` over HTTP op dezelfde poort, met de header
`Authorization: Bearer <token>`
([details](docs/INSTALL.md#mcp-for-ai-agents-http)):
`claude mcp add --transport http fubala http://localhost:8000/mcp --header "Authorization: Bearer <token>"`.
`python -m app.mcp` is alleen nog een verouderde (deprecated) stdio-proxy naar
`/mcp`. Tools:
`create_story`, `list_stories`, `get_story`, `story_action`
(queue/approve/reject), `add_story_note`, `wait_for_story`
(blokkeert met live progress-notificaties). Of direct REST:
`POST /api/v1/stories/{id}/queue|approve|reject|notes|evidence`.
**Operator-extra's**: `approve {override_verify, justification}` voor
werktree-artefacten, `retry {stage}`, `re-spec` — DB-chirurgie is nooit
nodig.

## Goed om te weten

- `spec phase produced no spec` betekent: het model heeft zijn output-budget
  verbrand aan denken (thinking) in plaats van de spec te schrijven. Fubala
  probeert het één keer opnieuw met een groter budget en een correctieve
  nudge; blijft dat zonder resultaat, dan faalt de story in plaats van dat
  stille narratie als spec wordt goedgekeurd. **Remedy:** verhoog
  `spec_max_output_tokens` in Settings → Application (leeg = de gateway-default `FUBALA_MAX_OUTPUT_TOKENS`, 16384) en
  retry de story.
- Provider-storingen (z.ai MidStream/timeouts én interne netwerkfouten /
  5xx) requeuen zichzelf met backoff, begrensd op
  `max_provider_retries` (default 5) pogingen — daarna `failed` met de
  laatste fout. Rate limits (quota, z.ai 1302) blijven onbegrensd geduldig. Afhankelijke stories wachten tijdens de retries en cascaden
  pas mee bij permanente fout of cancel. Verder: gehangen runs ruimt de
  watchdog. `failed`
  betekent: menselijk oordeel nodig.
- Elke merge herstart de server automatisch op de nieuwe code
  (self-update, met auto-revert als die niet boot).
- De menubalk-app (macos/dist/Fubala.app) notificeert OS-breed zodra een
  story bij jouw gate ligt.
- Reviewen doe je met evidence: lees de verify-uitkomst en de diff, niet het verdict. Afkeuren = concrete reden
  geven; de volgende coder-ronde krijgt die als opdracht.
- Wordt een spec na elkaar door de AI-review afgekeurd, dan parkeert de
  story bij jouw gate in plaats van eeuwig door te loopen: na
  `spec_reject_limit` (standaard 2) opeenvolgende afwijzingen. Dan kies
  jij: goedkeuren, afkeuren met nieuwe aanwijzingen, of annuleren. De
  teller reset bij elke goedkeuring (AI of mens).
