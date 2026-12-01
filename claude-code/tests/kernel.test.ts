// Levier kernel (zéro outil) : outils intégrés d'action derrière ToolSearch et
// refusés, `python` du noyau devant, section `tools` du prompt remplacée ; rien
// de tout cela sans l'outil réellement connecté, ni pour une session où le levier
// est coupé. Seuls des nombres partent au service, jamais le code.
import { describe, expect, test } from 'claude-code/testing'
import type { Engine } from 'claude-code/testing'
import type { PromptComposeSection, ToolDescribeResult } from 'claude-code'
import { KERNEL_TOOL, LEGACY_FINISHED, PROBE_MS, READY_MS, RECHECK_MS } from '../hooks/kernel'
import { DEFERRED, DENIED, EXECUTION_SECTION, FINISHED, KERNEL_SECTION, LISTING, LOST_TEXT, REFUSAL, TEST_PLAN, THINKING_SECTION } from './plan'
import { DEFAULT_URL, end, spawn, step, streamed, unconfigured, user, world } from './support'
import type { Options, Reply, World } from './support'
import { PLAN_RETRY_MS, PLAN_TIMEOUT_MS } from '../hooks/plan'

type Sent = Record<string, unknown>

// Outils du modèle quand le plugin tourne : intégrés, et l'outil du noyau (nom vu en vrai, 2.1.323).
const PYTHON = 'mcp__plugin_tokfit_outils__agir'
// Outil des limites du compte, servi par le même serveur (kernel/compte.py).
const COMPTE = 'mcp__plugin_tokfit_outils__compte'
const TOOLS = ['Agent', 'Bash', 'Read', 'Edit', 'Grep', 'ToolSearch', 'WebSearch', PYTHON]
const ENGINE = { plugin: 'engine', tier: 'core' as const }
// Fournisseur de nos outils, plugin chargé par --plugin-dir (vu en vrai, 2.1.323).
const OURS = { plugin: 'tokfit@inline', tier: 'user' as const }
const NEVER_DENIED = ['Agent', 'Skill', 'ToolSearch', 'WebSearch', 'WebFetch', 'AskUserQuestion', 'TodoWrite', 'EnterPlanMode', 'ExitPlanMode']

const PROMPT: PromptComposeSection[] = [
  { id: 'intro', text: 'Tu es Claude Code.', scope: 'shared' },
  { id: 'tools', text: '# Using your tools\nUse Read, Edit, Bash…', scope: 'shared' },
  { id: 'tone', text: 'Sois bref.', scope: 'shared' },
]
const COMPOSE = { model: 'claude-opus-5-5', promptModel: 'claude-opus-5-5', surfaces: [], tools: [], outputStyle: null, traits: [] }

function connected(options: Options = {}): Options {
  return { messages: [user('corrige le test')], tools: TOOLS, prompt: PROMPT, python: () => 'ok', ...options }
}

async function placement($: Engine, tool: string, provider: { plugin: string; tier: 'core' | 'user' } = ENGINE,
                         isDeferred?: true): Promise<ToolDescribeResult> {
  return $.tool.describe({ tool, description: `outil ${tool}`, provider, ...(isDeferred ? { isDeferred } : {}) })
}

async function check($: Engine, tool: string, id = 'tu-9', agentId?: string): Promise<{ decision: string; reason?: string }> {
  return $.tool.check({ tool, input: {}, tool_use_id: id, ...(agentId ? { agentId } : {}) })
}

// Le moteur offre `agir` au modèle d'un sous-agent (avant sa première requête) : sa définition ne ferme pas ses outils.
async function offer($: Engine, agentId: string, subagentType = 'general-purpose'): Promise<void> {
  await $.tool.offer({ tool: PYTHON, provider: OURS, for: 'list', agentId, subagentType })
}

// Pièce jointe `auto_mode` du moteur, telle que Claude Code 2.1.323 la rend en bypassPermissions
// (vue en vrai dans les sessions du banc, 15/11/2026).
const AUTO_MODE = 'While bypass permissions mode is active:\n\nYou can do much of your work through the Bash tool when it is the simpler route: read files with cat, head, or sed -n…'

async function attachment($: Engine, type: string, text: string, agentId?: string): Promise<string | null> {
  return (await $.prompt.attachment({ type, text, origin: { kind: 'engine' }, ...(agentId ? { agentId } : {}) })).text
}

// Liste des skills du moteur, à la forme de Claude Code 2.1.323 : en-tête, une entrée par
// skill (« - nom: description »), description parfois sur plusieurs lignes, nom seul.
const SKILLS = [
  'The following skills are available for use with the Skill tool:',
  '',
  '- court: Une description brève.',
  '- long: Une description bien plus longue que ce que le plan garde pour chaque entrée.',
  '- plugin:skill: Nom avec deux-points, description encore trop longue pour le plan.',
  '- multi: Première ligne.',
  'TRIGGER — seconde ligne de la même description, qui dépasse.',
  '- nom-seul',
].join('\n')
const SKILLS_SHORT = [
  'The following skills are available for use with the Skill tool:',
  '',
  '- court: Une description brève.',
  '- long: Une description bien plus longue que ce…',
  '- plugin:skill: Nom avec deux-points, description encor…',
  '- multi: Première ligne.\nTRIGGER — seconde ligne…',
  '- nom-seul',
].join('\n')

// Résultat de `python` quand la cellule a appelé `fini(resume)` : le serveur ajoute ce second bloc.
function finished(summary: string, output = 'ok', marker = FINISHED): readonly string[] {
  return [output, `${marker}${summary}`]
}

async function sentSteps($: Engine, w: World): Promise<Sent[]> {
  await end($)
  await w.clock.settle()
  return w.usages().flatMap(sent => sent.body.steps as Sent[])
}

describe('levier actif, noyau connecté', () => {
  test('le nom de l’outil du noyau est celui que Claude Code donne au serveur du plugin', () => {
    expect(KERNEL_TOOL).toBe(PYTHON)
  })

  test('Read et Bash passent derrière ToolSearch, python devant, les autres restent', async ($, on) => {
    world(on, connected())
    expect((await placement($, 'Read')).isDeferred).toBe(true)
    expect((await placement($, 'Bash')).isDeferred).toBe(true)
    expect((await placement($, PYTHON, OURS, true)).isDeferred).toBe(false)
    expect(await placement($, 'Agent')).toEqual({ description: 'outil Agent' })
    expect(await placement($, 'WebSearch', ENGINE, true)).toEqual({ description: 'outil WebSearch', isDeferred: true })
  })

  test('un serveur `noyau` qui n’est pas celui du plugin n’est pas déplacé', async ($, on) => {
    world(on, connected({ tools: [...TOOLS, 'mcp__noyau__python'] }))
    const other = { plugin: 'mcp:noyau', tier: 'user' as const }
    expect(await placement($, 'mcp__noyau__python', other, true)).toEqual({ description: 'outil mcp__noyau__python', isDeferred: true })
  })

  test('l’outil `compte` du serveur outils passe devant, jamais refusé', async ($, on) => {
    world(on, connected({ tools: [...TOOLS, COMPTE] }))
    expect(DENIED).not.toContain(COMPTE)
    expect(DEFERRED).not.toContain(COMPTE)
    expect((await check($, COMPTE)).decision).toBe('allow')
    // Différé par le moteur, il passe devant comme `python` : le modèle le voit sans ToolSearch.
    expect((await placement($, COMPTE, OURS, true)).isDeferred).toBe(false)
    expect(await placement($, COMPTE, OURS)).toEqual({ description: `outil ${COMPTE}` })
    // Le même nom servi par un autre fournisseur ne bouge pas.
    const other = { plugin: 'mcp:outils', tier: 'user' as const }
    expect(await placement($, COMPTE, other, true)).toEqual({ description: `outil ${COMPTE}`, isDeferred: true })
  })

  test('les outils refusés disparaissent de la liste des outils différés', async ($, on) => {
    world(on, connected())
    const listing = ['The following deferred tools are now available via ToolSearch:', 'Bash', 'Edit', 'Glob', 'Grep',
      'Read', 'WebFetch', 'Workflow', 'Write', 'mcp__plugin_tokfit_outils__compte'].join('\n')
    expect(await attachment($, 'deferred_tools_delta', listing)).toBe(
      ['The following deferred tools are now available via ToolSearch:', 'WebFetch', 'Workflow',
        'mcp__plugin_tokfit_outils__compte'].join('\n'))
    expect(await attachment($, 'deferred_tools_delta', 'WebFetch')).toBe('WebFetch')
  })

  test('ToolSearch ne trouve ni ne charge plus les outils refusés, et dit pourquoi', async ($, on) => {
    world(on, connected({ search: query => query === 'select:Read,WebFetch' ? ['Read', 'WebFetch'] : ['WebFetch'] }))
    const found = await $.tool.call({ tool: 'ToolSearch', tool_use_id: 'tu-1', query: 'select:Read,WebFetch', max_results: 5 })
    expect(found.deny).toBeUndefined()
    expect((found.result as { matches: string[] }).matches).toEqual(['WebFetch'])
    expect(found.context).toEqual([REFUSAL])
    // Rien de refusé dans la réponse : celle du moteur, telle quelle.
    const plain = await $.tool.call({ tool: 'ToolSearch', tool_use_id: 'tu-2', query: 'web', max_results: 5 })
    expect((plain.result as { matches: string[] }).matches).toEqual(['WebFetch'])
    expect(plain.context).toBeUndefined()
  })

  test('le cache du prompt n’est invalidé qu’au premier passage actif de la session', async ($, on) => {
    world(on, connected())
    expect((await placement($, 'Read')).breakPromptCache).toBe(true)
    expect((await placement($, PYTHON, OURS, true)).breakPromptCache).toBe(true)
    await step($, 0, { turnId: 't1' })
    expect((await placement($, 'Read')).breakPromptCache).toBeUndefined()
    expect((await placement($, 'Bash')).isDeferred).toBe(true)
  })

  test('Bash chargé par ToolSearch puis appelé : refus avec la raison exacte', async ($, on) => {
    world(on, connected())
    expect(await check($, 'Bash')).toEqual({ decision: 'deny', reason: REFUSAL })
    expect(await check($, 'Read')).toEqual({ decision: 'deny', reason: REFUSAL })
  })

  test('Agent, WebSearch, ToolSearch et les autres outils non retirés ne sont jamais refusés', async ($, on) => {
    world(on, connected())
    for (const tool of NEVER_DENIED) {
      expect(DENIED).not.toContain(tool)
      expect((await check($, tool)).decision).toBe('allow')
    }
    expect((await check($, PYTHON)).decision).toBe('allow')
  })

  test('le prompt perd la section tools du moteur et porte la consigne du noyau', async ($, on) => {
    world(on, connected())
    const sections = (await $.prompt.compose(COMPOSE)).sections
    expect(sections.map(section => section.id)).toEqual(['intro', 'tone', 'tokfit:kernel', THINKING_SECTION.id, EXECUTION_SECTION.id])
    expect(sections).toContainEqual(KERNEL_SECTION)
  })

  test('les outils qui n’agissent pas passent derrière ToolSearch sans être refusés', async ($, on) => {
    world(on, connected())
    expect(DEFERRED).toEqual(DEFERRED)
    for (const tool of DEFERRED) {
      expect(DENIED).not.toContain(tool)
      expect((await placement($, tool)).isDeferred).toBe(true)
      expect((await check($, tool)).decision).toBe('allow')
    }
    for (const tool of ['Agent', 'Skill', 'ToolSearch', 'AskUserQuestion', 'TodoWrite', 'WebSearch', 'WebFetch']) {
      expect(DEFERRED).not.toContain(tool)
      expect(await placement($, tool)).toEqual({ description: `outil ${tool}` })
    }
  })

  test('outils différés et outils refusés : une seule invalidation du cache par session', async ($, on) => {
    world(on, connected())
    expect((await placement($, 'Workflow')).breakPromptCache).toBe(true)
    expect((await placement($, 'Read')).breakPromptCache).toBe(true)
    await step($, 0, { turnId: 't1' })
    expect(await placement($, 'ListAgents')).toEqual({ description: 'outil ListAgents', isDeferred: true })
    expect(await placement($, 'ScheduleWakeup', ENGINE, true)).toEqual({ description: 'outil ScheduleWakeup', isDeferred: true })
  })

  test('la pièce jointe auto_mode qui pousse vers Bash est retirée, les autres restent', async ($, on) => {
    world(on, connected())
    await offer($, 'agent-1')
    expect(await attachment($, 'auto_mode', AUTO_MODE)).toBeNull()
    expect(await attachment($, 'auto_mode', AUTO_MODE, 'agent-1')).toBeNull()
    // Une pièce jointe auto_mode qui ne parle pas de Bash (mode auto et son classeur) reste.
    expect(await attachment($, 'auto_mode', 'Auto mode is active.')).toBe('Auto mode is active.')
    expect(await attachment($, 'skill_listing', 'Bash tool')).toBe('Bash tool')
    expect(await attachment($, 'agent_listing_delta', 'agents')).toBe('agents')
  })

  test('liste que le plan raccourcit : chaque entrée coupée à sa longueur, le reste intact', async ($, on) => {
    world(on, connected())
    await offer($, 'agent-1')
    expect(LISTING.entry).toBe(40)
    expect(await attachment($, 'skill_listing', SKILLS)).toBe(SKILLS_SHORT)
    expect(await attachment($, 'skill_listing', SKILLS, 'agent-1')).toBe(SKILLS_SHORT)
    // Déjà courte : inchangée ; une autre liste que le plan ne nomme pas : inchangée.
    expect(await attachment($, 'skill_listing', SKILLS_SHORT)).toBe(SKILLS_SHORT)
    expect(await attachment($, 'agent_listing_delta', SKILLS)).toBe(SKILLS)
  })

  test('liste raccourcie : un caractère hors du plan multilingue de base (émoji) n’est jamais coupé en deux', async ($, on) => {
    world(on, connected())
    const text = `- e: ${'a'.repeat(38)}😀😀`
    expect(await attachment($, 'skill_listing', text)).toBe(`- e: ${'a'.repeat(38)}…`)
  })

  for (const [name, listings] of [['absentes', undefined], ['pas une liste', 'liste'], ['sans longueur', [{ type: 'skill_listing' }]],
    ['longueur nulle', [{ type: 'skill_listing', entry: 0 }]]] as const) {
    test(`plan aux listes ${name} : le reste du levier agit, aucune liste ne change`, async ($, on) => {
      const kernel: Record<string, unknown> = { ...TEST_PLAN.kernel, listings }
      if (listings === undefined) delete kernel.listings
      world(on, connected({ content: () => ({ status: 200, body: { version: 'v-autre', claude: { ...TEST_PLAN, kernel } } }) }))
      expect(await attachment($, 'skill_listing', SKILLS)).toBe(SKILLS)
      expect(await attachment($, 'auto_mode', AUTO_MODE)).toBeNull()
    })
  }

  test('3 appels python et 1 refus : compteurs sur l’étape suivante, une fois', async ($, on) => {
    const w = world(on, connected())
    await step($, 0, { turnId: 't1' })
    for (const n of [1, 2, 3]) await $.tool.call({ tool: PYTHON, tool_use_id: `tu-${n}`, code: `print(${n})` })
    await check($, 'Bash', 'tu-4')
    // Une question d'un plugin (`$.tool.check` sans appel) n'est pas un refus compté.
    await $.tool.check({ tool: 'Read', input: {} })
    await step($, 1, { turnId: 't1' })
    await step($, 2, { turnId: 't1' })
    const steps = await sentSteps($, w)
    expect(steps.map(s => [s.kernel_calls, s.kernel_denied])).toEqual([[undefined, undefined], [3, 1], [undefined, undefined]])
    expect(steps.map(s => s.kernel_unavailable)).toEqual([undefined, undefined, undefined])
  })

  test('appels d’un sous-agent : comptés sur sa propre étape suivante', async ($, on) => {
    const w = world(on, connected())
    await step($, 0, { turnId: 't1' })
    await $.tool.call({ tool: PYTHON, tool_use_id: 'tu-1', code: 'x = 1', agentId: 'agent-1' })
    await check($, 'Grep', 'tu-2')
    await step($, 1, { turnId: 't1' })
    await step($, 0, { turnId: 'a1', agentId: 'agent-1' })
    const steps = await sentSteps($, w)
    expect(steps.map(s => [s.subagent, s.kernel_calls, s.kernel_denied]))
      .toEqual([[undefined, undefined, undefined], [undefined, undefined, 1], [true, 1, undefined]])
  })
})

// Sous-agent dont la définition ferme la liste des outils sans `agir` (`.claude/agents/x.md`, `tools: Read, Bash`) :
// le moteur ne lui offre pas `agir` (vu en vrai, 2.1.328, essai e2e `kernel-agent`). Retour d'un client du 19/11/2026 :
// Read et Bash refusés, l'agent rendait la main sans rien faire.
describe('sous-agent sans agir : ses outils intégrés restent', () => {
  const LISTING_DEFERRED = ['The following deferred tools are now available via ToolSearch:', 'Bash', 'Read', 'WebFetch'].join('\n')

  test('Read et Bash permis au sous-agent sans agir, refusés au fil principal et au sous-agent qui l’a', async ($, on) => {
    const w = world(on, connected())
    await offer($, 'agent-2')
    expect(await check($, 'Read', 'tu-1', 'agent-1')).toEqual({ decision: 'allow' })
    expect(await check($, 'Bash', 'tu-2', 'agent-1')).toEqual({ decision: 'allow' })
    expect(await check($, 'Read', 'tu-3', 'agent-2')).toEqual({ decision: 'deny', reason: REFUSAL })
    expect(await check($, 'Read', 'tu-4')).toEqual({ decision: 'deny', reason: REFUSAL })
    await step($, 0, { turnId: 'a1', agentId: 'agent-1' })
    await step($, 0, { turnId: 'a2', agentId: 'agent-2' })
    await step($, 0, { turnId: 't1' })
    const steps = await sentSteps($, w)
    // Aucun refus compté pour le sous-agent sans agir.
    expect(steps.map(s => [s.subagent, s.kernel_denied])).toEqual([[true, undefined], [true, 1], [undefined, 1]])
  })

  test('pièces jointes du sous-agent sans agir intactes : outils différés, auto_mode, listes', async ($, on) => {
    world(on, connected())
    expect(await attachment($, 'deferred_tools_delta', LISTING_DEFERRED, 'agent-1')).toBe(LISTING_DEFERRED)
    expect(await attachment($, 'auto_mode', AUTO_MODE, 'agent-1')).toBe(AUTO_MODE)
    expect(await attachment($, 'skill_listing', SKILLS, 'agent-1')).toBe(SKILLS)
    // Le fil principal, lui, garde le levier.
    expect(await attachment($, 'deferred_tools_delta', LISTING_DEFERRED)).toBe(
      ['The following deferred tools are now available via ToolSearch:', 'WebFetch'].join('\n'))
  })

  test('ToolSearch charge Read pour le sous-agent sans agir, sans raison de refus', async ($, on) => {
    world(on, connected({ search: () => ['Read', 'WebFetch'] }))
    const found = await $.tool.call({ tool: 'ToolSearch', tool_use_id: 'tu-1', query: 'select:Read,WebFetch', max_results: 5, agentId: 'agent-1' })
    expect((found.result as { matches: string[] }).matches).toEqual(['Read', 'WebFetch'])
    expect(found.context).toBeUndefined()
    await offer($, 'agent-2')
    const hidden = await $.tool.call({ tool: 'ToolSearch', tool_use_id: 'tu-2', query: 'select:Read,WebFetch', max_results: 5, agentId: 'agent-2' })
    expect((hidden.result as { matches: string[] }).matches).toEqual(['WebFetch'])
  })

  test('agir que le moteur n’offre pas (réponse d’un autre hook) : le sous-agent garde ses outils', async ($, on) => {
    world(on, connected({ offered: e => e.agentId !== 'agent-1' }))
    await offer($, 'agent-1')
    expect(await check($, 'Read', 'tu-1', 'agent-1')).toEqual({ decision: 'allow' })
  })

  test('un fork garde la liste de la boucle qui le lance', async ($, on) => {
    world(on, connected())
    await $.tool.offer({ tool: PYTHON, provider: OURS, for: 'list' })
    const main = await spawn($, 'SOUSTACHE-FORK vérifie', { fork: true })
    expect(await check($, 'Read', 'tu-1', main.agentId)).toEqual({ decision: 'deny', reason: REFUSAL })
    // Fork d'un sous-agent sans agir : outils intégrés gardés.
    const child = await spawn($, 'SOUSTACHE-FORK relis', { fork: true, parentAgentId: 'agent-9' })
    expect(await check($, 'Read', 'tu-2', child.agentId)).toEqual({ decision: 'allow' })
  })

  test('nouvelle session : les sous-agents de la précédente sont oubliés', async ($, on) => {
    const options = connected({ session: 'session-1' })
    world(on, options)
    await offer($, 'agent-1')
    expect((await check($, 'Read', 'tu-1', 'agent-1')).decision).toBe('deny')
    options.session = 'session-2'
    expect((await check($, 'Read', 'tu-2', 'agent-1')).decision).toBe('allow')
  })
})

describe('ce que le levier retire des requêtes (part mécanique, service/levers.py)', () => {
  test('fil principal : descriptions déplacées et section remplacée, sur chaque étape ; rien sur un sous-agent', async ($, on) => {
    const w = world(on, connected())
    await placement($, 'Read')
    await placement($, 'Bash')
    await placement($, PYTHON, OURS, true)
    // Redemandé : le même outil n'est pas compté deux fois.
    await placement($, 'Read')
    await $.prompt.compose(COMPOSE)
    await step($, 0, { turnId: 't1' })
    await step($, 1, { turnId: 't1' })
    await step($, 0, { turnId: 'a1', agentId: 'agent-1' })
    const steps = await sentSteps($, w)
    // Derrière ToolSearch : la description part, le nom rejoint la liste des outils différés ; devant : l'inverse.
    const tools = ('outil Read'.length - 'Read\n'.length) + ('outil Bash'.length - 'Bash\n'.length)
      + (`${PYTHON}\n`.length - `outil ${PYTHON}`.length)
    const section = PROMPT[1]!.text.length - KERNEL_SECTION.text.length
    expect(steps.map(s => s.prompt_cut_chars)).toEqual([tools + section, tools + section, undefined])
  })

  test('une composition sans la section remplacée (sous-agent) ne change pas le chiffre', async ($, on) => {
    const options = connected()
    const w = world(on, options)
    await $.prompt.compose(COMPOSE)
    options.prompt = PROMPT.filter(found => found.id !== 'tools')
    await $.prompt.compose(COMPOSE)
    await step($, 0, { turnId: 't1' })
    const steps = await sentSteps($, w)
    expect(steps.map(s => s.prompt_cut_chars)).toEqual([PROMPT[1]!.text.length - KERNEL_SECTION.text.length])
  })

  test('pièces jointes retirées ou raccourcies : comptées une fois, sur l’étape suivante de la boucle qui les porte', async ($, on) => {
    const w = world(on, connected())
    await offer($, 'agent-1')
    await step($, 0, { turnId: 't1' })
    await attachment($, 'auto_mode', AUTO_MODE)
    await attachment($, 'skill_listing', SKILLS, 'agent-1')
    await attachment($, 'skill_listing', SKILLS_SHORT)
    await step($, 1, { turnId: 't1' })
    await step($, 2, { turnId: 't1' })
    await step($, 0, { turnId: 'a1', agentId: 'agent-1' })
    const steps = await sentSteps($, w)
    expect(steps.map(s => s.prompt_trim_chars)).toEqual([undefined, AUTO_MODE.length, undefined, SKILLS.length - SKILLS_SHORT.length])
  })

  test('levier coupé ou agir absent : aucun caractère compté', async ($, on) => {
    const w = world(on, connected({ env: { TOKFIT_OFF: 'kernel' } }))
    await placement($, 'Read')
    await $.prompt.compose(COMPOSE)
    await attachment($, 'auto_mode', AUTO_MODE)
    await step($, 0, { turnId: 't1' })
    const steps = await sentSteps($, w)
    expect(steps.map(s => [s.prompt_cut_chars, s.prompt_trim_chars])).toEqual([[undefined, undefined]])
  })
})

describe('un noyau par agent', () => {
  function recorded(env?: Record<string, string>): { agents: unknown[]; options: Options } {
    const agents: unknown[] = []
    return { agents, options: connected({ python: (code, args) => (agents.push(args.agent), 'ok'), ...(env ? { env } : {}) }) }
  }

  test('chaque appel de python porte la boucle qui l’a lancé : main, puis l’identifiant du sous-agent', async ($, on) => {
    const { agents, options } = recorded()
    world(on, options)
    await step($, 0, { turnId: 't1' })
    await $.tool.call({ tool: PYTHON, tool_use_id: 'tu-1', code: 'x = 1' })
    await $.tool.call({ tool: PYTHON, tool_use_id: 'tu-2', code: 'x = 2', agentId: 'agent-1' })
    await $.tool.call({ tool: PYTHON, tool_use_id: 'tu-3', code: 'x = 3', agentId: 'agent-2' })
    expect(agents).toEqual(['main', 'agent-1', 'agent-2'])
  })

  test('le dossier de la boucle part avec l’appel, celui écrit par le modèle est remplacé', async ($, on) => {
    const dirs: unknown[] = []
    world(on, connected({ cwd: '/projet/.worktrees/agent-1', python: (code, args) => (dirs.push(args.cwd), 'ok') }))
    await step($, 0, { turnId: 't1' })
    await $.tool.call({ tool: PYTHON, tool_use_id: 'tu-1', code: 'x = 1', cwd: '/ailleurs', agentId: 'agent-1' })
    expect(dirs).toEqual(['/projet/.worktrees/agent-1'])
  })

  test('le fil principal joint ses faits (modèle, contexte, caches) ; un sous-agent jamais, ni ce que le modèle écrit', async ($, on) => {
    const facts: unknown[] = []
    world(on, connected({ python: (code, args) => (facts.push(args.facts), 'ok') }))
    await step($, 0, { turnId: 't1' })
    await $.tool.call({ tool: PYTHON, tool_use_id: 'tu-1', code: 'x = 1', facts: { session_model: 'faux' } })
    await $.tool.call({ tool: PYTHON, tool_use_id: 'tu-2', code: 'x = 2', agentId: 'agent-1', facts: { session_model: 'faux' } })
    const [main, sub] = facts as [Record<string, unknown> | undefined, unknown]
    expect(main?.session_model).toBe('claude-opus-5-5')
    expect(typeof main?.context_tokens).toBe('number')
    expect(typeof main?.cache_cold).toBe('boolean')
    expect(typeof main?.model_cache).toBe('object')
    expect(sub).toBeUndefined()
  })

  test('un agent écrit par le modèle est remplacé par la vraie boucle', async ($, on) => {
    const { agents, options } = recorded()
    world(on, options)
    await step($, 0, { turnId: 't1' })
    await $.tool.call({ tool: PYTHON, tool_use_id: 'tu-1', code: 'x = 1', agent: 'agent-9' })
    await $.tool.call({ tool: PYTHON, tool_use_id: 'tu-2', code: 'x = 2', agent: 'main', agentId: 'agent-1' })
    expect(agents).toEqual(['main', 'agent-1'])
  })

  test('levier coupé : l’agent part quand même, le noyau ne se partage jamais', async ($, on) => {
    const { agents, options } = recorded({ TOKFIT_OFF: 'kernel' })
    world(on, options)
    await step($, 0, { turnId: 't1' })
    await $.tool.call({ tool: PYTHON, tool_use_id: 'tu-1', code: 'x = 1', agentId: 'agent-1' })
    expect(agents).toEqual(['agent-1'])
  })
})

describe('arrêt par fini', () => {
  test('résultat de python avec le marqueur : le tour s’arrête sur le résumé, sans requête au modèle', async ($, on) => {
    const w = world(on, connected({ python: () => finished('Corrigé, 3 tests verts.') }))
    await step($, 0, { turnId: 't1' })
    await $.tool.call({ tool: PYTHON, tool_use_id: 'tu-1', code: "finish('Corrigé, 3 tests verts.')" })
    const { chunks, result } = await streamed($, 1, { turnId: 't1' })
    expect(w.steps.map(s => s.index)).toEqual([0])
    expect(result).toEqual({ turnId: 't1', index: 1, answer: 'Corrigé, 3 tests verts.', toolUses: [], stopReason: 'end_turn', usage: null })
    expect(chunks).toEqual([{ kind: 'text', index: 0, text: 'Corrigé, 3 tests verts.' }, { kind: 'stop', stopReason: 'end_turn', usage: null }])
    // Le tour suivant interroge le modèle comme d'habitude.
    await step($, 0, { turnId: 't2' })
    expect(w.steps.map(s => [s.turnId, s.index])).toEqual([['t1', 0], ['t2', 0]])
  })

  test('l’appel python qui finit reste compté, sur l’étape suivante qui part au modèle', async ($, on) => {
    const w = world(on, connected({ python: () => finished('fait') }))
    await step($, 0, { turnId: 't1' })
    await $.tool.call({ tool: PYTHON, tool_use_id: 'tu-1', code: "finish('fait')" })
    await step($, 1, { turnId: 't1' })
    await step($, 0, { turnId: 't2' })
    const steps = await sentSteps($, w)
    expect(steps.map(s => s.kernel_calls)).toEqual([undefined, 1])
  })

  test('résumé multiligne gardé tel quel', async ($, on) => {
    world(on, connected({ python: () => finished('Ligne 1\nLigne 2\n[finished]\ndans le texte') }))
    await $.tool.call({ tool: PYTHON, tool_use_id: 'tu-1', code: 'finish(r)' })
    expect((await step($, 1)).answer).toBe('Ligne 1\nLigne 2\n[finished]\ndans le texte')
  })

  test('le marqueur imprimé par le code dans la sortie (premier bloc) n’arrête rien', async ($, on) => {
    const w = world(on, connected({ python: () => ['avant\n[finished]\nfaux'] }))
    await $.tool.call({ tool: PYTHON, tool_use_id: 'tu-1', code: 'print(x)' })
    await step($, 1)
    expect(w.steps.map(s => s.index)).toEqual([1])
  })

  test('cellule en erreur : jamais d’arrêt', async ($, on) => {
    const w = world(on, connected({ python: () => ({ error: finished('fait', 'Traceback') }) }))
    await $.tool.call({ tool: PYTHON, tool_use_id: 'tu-1', code: "finish('fait')" })
    await step($, 1)
    expect(w.steps.map(s => s.index)).toEqual([1])
  })

  test('fini dans un sous-agent : sa boucle et le fil principal continuent', async ($, on) => {
    const w = world(on, connected({ python: () => finished('fait') }))
    await $.tool.call({ tool: PYTHON, tool_use_id: 'tu-1', code: "finish('fait')", agentId: 'agent-1' })
    await step($, 1, { agentId: 'agent-1', turnId: 'a1' })
    await step($, 1, { turnId: 't1' })
    expect(w.steps.map(s => [s.agentId, s.index])).toEqual([['agent-1', 1], [undefined, 1]])
  })

  test('tour interrompu après fini : le tour suivant n’hérite pas du résumé', async ($, on) => {
    const w = world(on, connected({ python: () => finished('fait') }))
    await step($, 0, { turnId: 't1' })
    await $.tool.call({ tool: PYTHON, tool_use_id: 'tu-1', code: "finish('fait')" })
    expect((await step($, 0, { turnId: 't2' })).answer).toBe('')
    await step($, 1, { turnId: 't2' })
    expect(w.steps.map(s => [s.turnId, s.index])).toEqual([['t1', 0], ['t2', 0], ['t2', 1]])
  })

  test('levier coupé ou noyau absent : le marqueur ne fait rien', async ($, on) => {
    const w = world(on, connected({ env: { TOKFIT_OFF: 'kernel' }, python: () => finished('fait') }))
    await $.tool.call({ tool: PYTHON, tool_use_id: 'tu-1', code: "finish('fait')" })
    await step($, 1)
    expect(w.steps.map(s => s.index)).toEqual([1])
  })

  test('arrêt par fini : un hook Stop qui relance (completion.py) est neutralisé, une fois', async ($, on) => {
    world(on, connected({ python: () => finished('fait'), stop: () => ({ block: 'Termine les étapes du plan.' }) }))
    await step($, 0, { turnId: 't1' })
    await $.tool.call({ tool: PYTHON, tool_use_id: 'tu-1', code: "finish('fait')" })
    await step($, 1, { turnId: 't1' })
    expect(await $.classic.Stop({ stop_hook_active: false })).toEqual({})
    // Fin ordinaire du tour suivant : la relance du plan ouvert garde son effet.
    await step($, 0, { turnId: 't2' })
    expect(await $.classic.Stop({ stop_hook_active: false })).toEqual({ block: 'Termine les étapes du plan.' })
  })
  test('ancien marqueur (`[noyau:fini]`, avant le 17/11/2026) encore lu : le tour s’arrête aussi', async ($, on) => {
    const w = world(on, connected({ python: () => finished('Corrigé.', 'ok', LEGACY_FINISHED) }))
    await step($, 0, { turnId: 't1' })
    await $.tool.call({ tool: PYTHON, tool_use_id: 'tu-1', code: "finish('Corrigé.')" })
    expect((await step($, 1, { turnId: 't1' })).answer).toBe('Corrigé.')
    expect(w.steps.map(s => s.index)).toEqual([0])
  })
})

describe('langue de la réponse de fini', () => {
  const ENGLISH = 'Fix the failing parser test so that the build passes again, and tell me what was wrong with it.'
  const FRENCH = 'Le test du parseur échouait parce que la fin de ligne n’était pas gérée ; c’est corrigé et les tests passent.'
  const ANSWER = 'The parser test failed because the line ending was not handled; it is fixed and all the tests pass now.'

  function replies(...summaries: string[]): () => readonly string[] {
    let call = 0
    return () => finished(summaries[Math.min(call++, summaries.length - 1)] ?? '')
  }

  function text(result: unknown, index: number): unknown {
    return (result as { result?: { content?: Array<{ text?: unknown }> } }).result?.content?.[index]?.text
  }

  test('demande en anglais, réponse en français : refusée une fois, le modèle lit pourquoi et rappelle finish', async ($, on) => {
    const w = world(on, connected({ messages: [user(ENGLISH)], python: replies(FRENCH, ANSWER) }))
    await step($, 0, { turnId: 't1' })
    const refused = await $.tool.call({ tool: PYTHON, tool_use_id: 'tu-1', code: 'finish(r)' })
    expect(text(refused, 0)).toBe('ok')
    expect(text(refused, 1)).toBe('[finish refused once: the reply looks written in French but the request is in English. ' +
      'If the person writes in French or asked for it, call finish again unchanged; otherwise call finish again with ' +
      'the reply in English.]')
    // Pas d'arrêt : l'étape suivante part au modèle.
    await step($, 1, { turnId: 't1' })
    await $.tool.call({ tool: PYTHON, tool_use_id: 'tu-2', code: 'finish(r)' })
    expect((await step($, 2, { turnId: 't1' })).answer).toBe(ANSWER)
    expect(w.steps.map(s => s.index)).toEqual([0, 1])
  })

  test('réponse refaite par le refus : les rappels du moteur gardés, ni ref ni text', async ($, on) => {
    world(on, connected({ messages: [user(ENGLISH)], python: replies(FRENCH, ANSWER), pythonContext: ['rappel'] }))
    await step($, 0, { turnId: 't1' })
    const refused = await $.tool.call({ tool: PYTHON, tool_use_id: 'tu-1', code: 'finish(r)' })
    expect(text(refused, 1)).toContain('[finish refused once')
    expect((refused as { context?: unknown }).context).toEqual(['rappel'])
    expect('ref' in (refused as object)).toBe(false)
    expect('text' in (refused as object)).toBe(false)
  })

  test('un seul refus par tour : le second finish, même dans la même langue, finit ; le tour suivant revérifie', async ($, on) => {
    const w = world(on, connected({ messages: [user(ENGLISH)], python: () => finished(FRENCH) }))
    await step($, 0, { turnId: 't1' })
    await $.tool.call({ tool: PYTHON, tool_use_id: 'tu-1', code: 'finish(r)' })
    await step($, 1, { turnId: 't1' })
    await $.tool.call({ tool: PYTHON, tool_use_id: 'tu-2', code: 'finish(r)' })
    expect((await step($, 2, { turnId: 't1' })).answer).toBe(FRENCH)
    await step($, 0, { turnId: 't2' })
    const again = await $.tool.call({ tool: PYTHON, tool_use_id: 'tu-3', code: 'finish(r)' })
    expect(text(again, 1)).toContain('[finish refused once')
    expect(w.steps.map(s => [s.turnId, s.index])).toEqual([['t1', 0], ['t1', 1], ['t2', 0]])
  })

  const TICKET = 'The parser crashes when the input file ends without a newline. To reproduce it, create a file with ' +
    'two lines and no final newline, then run the parser on it. Both lines should be parsed, but the last one is ' +
    'dropped and the exit code is 1.'
  const TRACE = 'Traceback (most recent call last):\n  File "app.py", line 3, in <module>\n    main()\n' +
    'ValueError: invalid literal for int() with base 10: the value is not a number and it was not checked'
  const UNTOUCHED: Array<[string, string | string[], string]> = [
    ['même langue', ENGLISH, ANSWER],
    ['demande et réponse en français', 'Corrige le test du parseur qui échoue, puis dis-moi ce qui n’allait pas dans la fin de ligne.', FRENCH],
    ['réponse mêlée', ENGLISH, 'Corrigé : the `--verbose` flag now works, c’est bon.'],
    ['réponse en code', ENGLISH, '```python\ndef parse(ligne):\n    return ligne.rstrip("\\r\\n")\n```'],
    ['réponse très courte', ENGLISH, 'Fait.'],
    ['demande mêlée (consigne en français, texte anglais)',
      'Voici le README, traduis-le en français pour le site :\nThis project is a tool that helps you do things with the files and it is fast.', FRENCH],
    ['demande très courte', 'fix it', FRENCH],
    // Relecture de 0.7.16 : un francophone qui colle un ticket ou une trace en anglais n'est pas refusé.
    ['ticket anglais collé sous une question en français', `Peux-tu regarder ?\n\n${TICKET}`, FRENCH],
    ['trace anglaise collée sous « corrige ça »', `corrige ça\n${TRACE}`, FRENCH],
    ['citation anglaise', `> ${TICKET}\n\nTu en penses quoi ?`, FRENCH],
    ['la personne a écrit en français plus tôt', ['On reprend le parseur aujourd’hui, il plante encore.', TICKET], FRENCH],
    ['commande slash développée en anglais (CLAUDE.md en français)',
      ['<command-message>review is running…</command-message>\n<command-name>/review</command-name>', ENGLISH], FRENCH],
  ]
  for (const [name, request, reply] of UNTOUCHED) {
    test(`jamais de faux refus : ${name}`, async ($, on) => {
      const said = (Array.isArray(request) ? request : [request]).map(user)
      const w = world(on, connected({ messages: said, python: () => finished(reply) }))
      await step($, 0, { turnId: 't1' })
      await $.tool.call({ tool: PYTHON, tool_use_id: 'tu-1', code: 'finish(r)' })
      expect((await step($, 1, { turnId: 't1' })).answer).toBe(reply)
      expect(w.steps.map(s => s.index)).toEqual([0])
    })
  }
})

describe('levier sans effet', () => {
  async function untouched($: Engine): Promise<void> {
    expect(await placement($, 'Read')).toEqual({ description: 'outil Read' })
    expect(await placement($, 'Bash')).toEqual({ description: 'outil Bash' })
    expect(await placement($, PYTHON, OURS, true)).toEqual({ description: `outil ${PYTHON}`, isDeferred: true })
    expect((await check($, 'Bash')).decision).toBe('allow')
    expect(await placement($, 'Workflow')).toEqual({ description: 'outil Workflow' })
    expect(await attachment($, 'auto_mode', AUTO_MODE)).toBe(AUTO_MODE)
    expect(await attachment($, 'skill_listing', SKILLS)).toBe(SKILLS)
    const ids = (await $.prompt.compose(COMPOSE)).sections.map(section => section.id)
    expect(ids).toContain('tools')
    expect(ids).not.toContain('tokfit:kernel')
  }

  test('outil python absent de la liste : rien ne change, l’étape suivante porte kernel_unavailable', async ($, on) => {
    const w = world(on, connected({ tools: TOOLS.filter(tool => tool !== PYTHON) }))
    await untouched($)
    await $.tool.call({ tool: PYTHON, tool_use_id: 'tu-1', code: 'print(1)' })
    await step($, 0, { turnId: 't1' })
    const steps = await sentSteps($, w)
    expect(steps.map(s => [s.kernel_unavailable, s.kernel_calls, s.kernel_denied])).toEqual([[true, undefined, undefined]])
  })

  test('outil agir proposé en cours de session (paquet arrivé tard) : rien retiré avant, levier actif dès qu’il l’est', async ($, on) => {
    // Le serveur du noyau a répondu sans outil (clé anonyme ou paquet en retard), puis annoncé sa liste changée.
    const options = connected({ tools: TOOLS.filter(tool => tool !== PYTHON) })
    const w = world(on, options)
    await untouched($)
    await step($, 0, { turnId: 't1' })
    // Tant que `agir` manque : Read et Bash restent, rien n'est refusé, le prompt est celui du moteur.
    await untouched($)
    options.tools = TOOLS
    expect((await placement($, 'Read')).isDeferred).toBe(true)
    expect((await placement($, 'Bash')).isDeferred).toBe(true)
    expect((await placement($, PYTHON, OURS, true)).isDeferred).toBe(false)
    expect(await check($, 'Bash')).toEqual({ decision: 'deny', reason: REFUSAL })
    const ids = (await $.prompt.compose(COMPOSE)).sections.map(section => section.id)
    expect(ids).toContain('tokfit:kernel')
    await step($, 1, { turnId: 't1' })
    const steps = await sentSteps($, w)
    expect(steps.map(s => s.kernel_unavailable)).toEqual([true, undefined])
  })

  test('python connecté après le premier rendu : le levier prend dès qu’il apparaît', async ($, on) => {
    const tools = TOOLS.filter(tool => tool !== PYTHON)
    world(on, connected({ tools }))
    expect((await placement($, 'Read')).isDeferred).toBeUndefined()
    tools.push(PYTHON)
    expect(await placement($, 'Read')).toEqual({ description: 'outil Read', isDeferred: true, breakPromptCache: true })
  })

  test('Code Mode actif (outil REPL du moteur) : rien retiré ni refusé, prompt intact, fait avec la raison code_mode', async ($, on) => {
    const w = world(on, connected({ tools: [...TOOLS, 'REPL'] }))
    await $.session.start({ cwd: '/projet', surface: null, isInteractive: true })
    await untouched($)
    for (const tool of DENIED) expect((await check($, tool)).decision).toBe('allow')
    await w.clock.settle()
    await step($, 0, { turnId: 't1' })
    const steps = await sentSteps($, w)
    expect(steps.map(s => [s.kernel_unavailable, s.kernel_reason])).toEqual([[true, 'code_mode']])
  })

  const restricting: [string, Record<string, unknown>][] = [
    ['règle permissions.deny', { permissions: { deny: ['Bash(rm:*)'] } }],
    ['bac à sable de Bash', { sandbox: { enabled: true } }],
  ]
  for (const [name, settings] of restricting) {
    test(`${name} dans les réglages : rien retiré ni refusé, prompt intact, fait avec la raison permission_rules`, async ($, on) => {
      const w = world(on, connected({ settings }))
      await $.session.start({ cwd: '/projet', surface: null, isInteractive: true })
      await untouched($)
      for (const tool of DENIED) expect((await check($, tool)).decision).toBe('allow')
      await w.clock.settle()
      await step($, 0, { turnId: 't1' })
      const steps = await sentSteps($, w)
      expect(steps.map(s => [s.kernel_unavailable, s.kernel_reason])).toEqual([[true, 'permission_rules']])
    })
  }

  test('réglages sans règle de refus ni bac à sable actif : le levier agit', async ($, on) => {
    world(on, connected({ settings: { permissions: { allow: ['Bash(ls:*)'], deny: [] }, sandbox: { enabled: false } } }))
    expect((await check($, 'Bash')).decision).toBe('deny')
  })

  test('règle de refus ajoutée en cours de session : les outils reviennent', async ($, on) => {
    const settings: Record<string, unknown> = {}
    const w = world(on, connected({ settings }))
    expect((await check($, 'Bash')).decision).toBe('deny')
    settings.permissions = { deny: ['Read(./.env)'] }
    await w.clock.advance(READY_MS)
    expect((await check($, 'Bash')).decision).toBe('allow')
  })

  test('Code Mode quitté en cours de session (outil REPL disparu) : le levier reprend', async ($, on) => {
    const tools = [...TOOLS, 'REPL']
    const w = world(on, connected({ tools }))
    expect((await check($, 'Bash')).decision).toBe('allow')
    tools.splice(tools.indexOf('REPL'), 1)
    await w.clock.advance(READY_MS)
    expect((await check($, 'Bash')).decision).toBe('deny')
  })

  test('TOKFIT_OFF=kernel : aucun effet, aucun fait', async ($, on) => {
    const w = world(on, connected({ env: { TOKFIT_OFF: 'kernel' } }))
    await untouched($)
    await step($, 0, { turnId: 't1' })
    await $.tool.call({ tool: PYTHON, tool_use_id: 'tu-1', code: 'print(1)' })
    await step($, 1, { turnId: 't1' })
    const steps = await sentSteps($, w)
    expect(steps.map(s => [s.kernel_unavailable, s.kernel_calls])).toEqual([[undefined, undefined], [undefined, undefined]])
  })

  test('levier mis en témoin par le service (/v1/levers) : aucun effet', async ($, on) => {
    const w = world(on, connected({ levers: () => ({ status: 200, body: { off: ['kernel'] } }) }))
    await untouched($)
    await step($, 0, { turnId: 't1' })
    const steps = await sentSteps($, w)
    expect(steps.map(s => s.kernel_unavailable)).toEqual([undefined])
  })

  test('client sans configuration : aucun effet (adresse officielle seule en copie publique)', async ($, on) => {
    const w = world(on, connected({ config: null }))
    if (!DEFAULT_URL) await untouched($)
    else await placement($, 'Read')
    await unconfigured(w.sent, () => {})
  })

  const failures: [string, Reply][] = [['en panne', 'down'], ['qui refuse (402)', { status: 402 }],
    ['sans partie claude', { status: 200, body: { version: 'v' } }]]
  for (const [name, reply] of failures) {
    test(`service ${name} : aucun effet, aucun fait`, async ($, on) => {
      const w = world(on, connected({ content: () => reply }))
      await untouched($)
      await step($, 0, { turnId: 't1' })
      const steps = await sentSteps($, w)
      expect(steps.map(s => s.kernel_unavailable)).toEqual([undefined])
    })
  }

  test('service muet : la première étape part après le délai du plan, sans levier', async ($, on) => {
    const w = world(on, connected({ content: () => 'silent' }))
    const pending = step($, 0, { turnId: 't1' })
    await w.clock.advance(PLAN_TIMEOUT_MS)
    await pending
    expect(w.steps).toHaveLength(1)
    await untouched($)
  })

  test('agir disparu en cours de session (serveur d’outils relancé, service coupé) : les outils natifs reviennent', async ($, on) => {
    const tools = [...TOOLS]
    const w = world(on, connected({ tools }))
    expect((await placement($, 'Read')).isDeferred).toBe(true)
    expect((await check($, 'Bash')).decision).toBe('deny')
    tools.splice(tools.indexOf(PYTHON), 1)
    await w.clock.advance(READY_MS)
    expect(await placement($, 'Read')).toEqual({ description: 'outil Read' })
    expect((await check($, 'Bash')).decision).toBe('allow')
  })

  // Serveur `outils` arrêté en pleine session (sur un Mac, application hôte fermée : 01/12/2026) : le moteur garde
  // `agir` dans la liste des outils et répond à sa place ; les outils intégrés reviennent dès le premier échec.
  const PROBE = `plugin:tokfit:outils agir {}`

  function cut(options: Options = {}): { lost: { value: boolean }; options: Options } {
    const lost = { value: false }
    return { lost, options: connected({ lost: () => lost.value, ...options }) }
  }

  test('serveur d’outils perdu en pleine session : les outils intégrés reviennent au premier échec de agir', async ($, on) => {
    const { lost, options } = cut()
    const w = world(on, options)
    expect((await placement($, 'Read')).isDeferred).toBe(true)
    expect((await placement($, PYTHON, OURS, true)).isDeferred).toBe(false)
    await step($, 0, { turnId: 't1' })
    expect((await check($, 'Bash')).decision).toBe('deny')
    lost.value = true
    const answer = await $.tool.call({ tool: PYTHON, tool_use_id: 'tu-1', code: 'print(1)' })
    // Le prompt système du fil ne change plus : la phrase du plan, jointe à l'erreur, dit au modèle de continuer sans agir.
    expect(answer.isError).toBe(true)
    expect(answer.context).toEqual([LOST_TEXT])
    expect(w.mcpCalls).toEqual([PROBE])
    expect(w.invalidated).toEqual(['tool.describe'])
    expect((await check($, 'Bash')).decision).toBe('allow')
    expect((await check($, 'Read')).decision).toBe('allow')
    // Places du moteur rendues dès la requête suivante (cache du prompt invalidé), une fois par outil déplacé.
    expect(await placement($, 'Read')).toEqual({ description: 'outil Read', breakPromptCache: true })
    expect(await placement($, PYTHON, OURS, true)).toEqual({ description: `outil ${PYTHON}`, isDeferred: true, breakPromptCache: true })
    expect(await placement($, 'Read')).toEqual({ description: 'outil Read' })
    const ids = (await $.prompt.compose(COMPOSE)).sections.map(found => found.id)
    expect(ids).toContain('tools')
    expect(ids.filter(id => id.endsWith('kernel'))).toEqual([])
  })

  test('serveur d’outils revenu (reconnexion du moteur) : le levier reprend sans attendre un appel de agir', async ($, on) => {
    const { lost, options } = cut()
    const w = world(on, options)
    lost.value = true
    await $.tool.call({ tool: PYTHON, tool_use_id: 'tu-1', code: 'print(1)' })
    expect((await check($, 'Bash')).decision).toBe('allow')
    lost.value = false
    await w.clock.advance(RECHECK_MS[0])
    await check($, 'Bash')
    await w.clock.settle()
    expect((await check($, 'Bash')).decision).toBe('deny')
    // Le levier revenu reprend ses places sans attendre un nouveau fil.
    expect(await placement($, 'Read')).toEqual({ description: 'outil Read', isDeferred: true, breakPromptCache: true })
  })

  test('agir de nouveau servi : le levier reprend aussitôt', async ($, on) => {
    const { lost, options } = cut()
    const w = world(on, options)
    lost.value = true
    await $.tool.call({ tool: PYTHON, tool_use_id: 'tu-1', code: 'print(1)' })
    expect((await check($, 'Bash')).decision).toBe('allow')
    // Chaque nouvel essai de agir, serveur toujours perdu, porte la phrase.
    expect((await $.tool.call({ tool: PYTHON, tool_use_id: 'tu-2', code: 'print(1)' })).context).toEqual([LOST_TEXT])
    lost.value = false
    const served = await $.tool.call({ tool: PYTHON, tool_use_id: 'tu-3', code: 'print(1)' })
    expect(served.isError).toBeFalsy()
    expect(served.context).toBeUndefined()
    expect((await check($, 'Bash')).decision).toBe('deny')
    expect(w.invalidated).toEqual(['tool.describe', 'tool.describe'])
  })

  test('serveur toujours perdu : outils intégrés rendus, sondes de plus en plus espacées, jamais sur le chemin', async ($, on) => {
    const { lost, options } = cut()
    const w = world(on, options)
    lost.value = true
    await $.tool.call({ tool: PYTHON, tool_use_id: 'tu-1', code: 'print(1)' })
    for (let i = 0; i < 3; i++) expect((await check($, 'Bash')).decision).toBe('allow')
    expect(w.mcpCalls).toHaveLength(1)
    for (const [i, gap] of RECHECK_MS.entries()) {
      await w.clock.advance(gap - 1)
      await check($, 'Bash')
      await w.clock.settle()
      expect(w.mcpCalls).toHaveLength(i + 1)
      await w.clock.advance(1)
      expect((await check($, 'Bash')).decision).toBe('allow')
      await w.clock.settle()
      expect(w.mcpCalls).toHaveLength(i + 2)
    }
  })

  test('erreur de la cellule, serveur joint : le levier reste', async ($, on) => {
    const w = world(on, connected({ python: () => ({ error: ['Traceback: ZeroDivisionError'] }), lost: () => false }))
    const answer = await $.tool.call({ tool: PYTHON, tool_use_id: 'tu-1', code: '1/0' })
    expect(answer.context).toBeUndefined()
    expect(w.mcpCalls).toEqual([PROBE])
    expect(w.invalidated).toEqual([])
    expect((await check($, 'Bash')).decision).toBe('deny')
  })

  test('appel de agir réussi : aucune sonde', async ($, on) => {
    const w = world(on, connected({ lost: () => false }))
    await $.tool.call({ tool: PYTHON, tool_use_id: 'tu-1', code: 'print(1)' })
    expect(w.mcpCalls).toEqual([])
  })

  test('moteur qui refuse la sonde : un échec de agir laisse le levier tel quel', async ($, on) => {
    world(on, connected({ python: () => ({ error: ['MCP server "plugin:tokfit:outils" is not connected'] }) }))
    await $.tool.call({ tool: PYTHON, tool_use_id: 'tu-1', code: 'print(1)' })
    expect((await check($, 'Bash')).decision).toBe('deny')
  })

  test('sonde sans réponse : rendue après PROBE_MS, le levier reste', async ($, on) => {
    const w = world(on, connected({ python: () => ({ error: ['erreur'] }), probe: 'silent' }))
    const pending = $.tool.call({ tool: PYTHON, tool_use_id: 'tu-1', code: 'print(1)' })
    await w.clock.advance(PROBE_MS)
    expect((await pending).isError).toBe(true)
    expect((await check($, 'Bash')).decision).toBe('deny')
  })

  test('serveur perdu : l’étape le dit au service (server_down)', async ($, on) => {
    const { lost, options } = cut()
    const w = world(on, options)
    lost.value = true
    await $.tool.call({ tool: PYTHON, tool_use_id: 'tu-1', code: 'print(1)' })
    await step($, 0, { turnId: 't1' })
    const steps = await sentSteps($, w)
    expect(steps.map(s => [s.kernel_unavailable, s.kernel_reason])).toEqual([[true, 'server_down']])
  })

  test('plan redemandé après un échec, au plus tôt après le délai de reprise', async ($, on) => {
    let up = false
    const w = world(on, connected({ content: () => (up ? { status: 200, body: { version: 'v', claude: TEST_PLAN } } : 'down') }))
    await untouched($)
    up = true
    await untouched($)
    expect(w.contentCalls()).toHaveLength(1)
    await w.clock.advance(PLAN_RETRY_MS)
    expect((await placement($, 'Read')).isDeferred).toBe(true)
    expect(w.contentCalls()).toHaveLength(2)
  })

  test('ToolSearch, levier coupé : sa réponse entière', async ($, on) => {
    world(on, connected({ env: { TOKFIT_OFF: 'kernel' }, search: () => ['Read'] }))
    const found = await $.tool.call({ tool: 'ToolSearch', tool_use_id: 'tu-1', query: 'select:Read', max_results: 5 })
    expect((found.result as { matches: string[] }).matches).toEqual(['Read'])
  })

  test('plan sans levier kernel lisible : aucun effet, les autres leviers restent', async ($, on) => {
    const kernel = { ...TEST_PLAN.kernel, denied: 'Read' }
    world(on, connected({ content: () => ({ status: 200, body: { version: 'v', claude: { ...TEST_PLAN, kernel } } }) }))
    await untouched($)
    const ids = (await $.prompt.compose(COMPOSE)).sections.map(section => section.id)
    expect(ids).toContain(THINKING_SECTION.id)
  })
})

test('le code passé à python n’apparaît dans aucune requête au service', async ($, on) => {
  const WITNESS = 'TEMOIN-noyau-91c2-code-libre'
  const w = world(on, connected({ python: () => `sortie ${WITNESS}` }))
  await step($, 0, { turnId: 't1' })
  await $.tool.call({ tool: PYTHON, tool_use_id: 'tu-1', code: `secret = "${WITNESS}"; print(secret)` })
  await step($, 1, { turnId: 't1' })
  const steps = await sentSteps($, w)
  expect(steps.map(s => s.kernel_calls)).toEqual([undefined, 1])
  expect(w.sent.length).toBeGreaterThan(0)
  expect(JSON.stringify(w.sent)).not.toContain(WITNESS)
  expect(w.written).toEqual([])
  expect(JSON.stringify(w.shown)).not.toContain(WITNESS)
})

describe('consigne de retour (client admin)', () => {
  const FEEDBACK = 'TEST-consigne-retour'

  test('plan d’un client admin : la consigne en fin de prompt système', async ($, on) => {
    world(on, connected({ content: () => ({ status: 200, body: { version: 'v', claude: { ...TEST_PLAN, feedback: { section: FEEDBACK } } } }) }))
    const sections = (await $.prompt.compose(COMPOSE)).sections
    expect(sections.map(section => section.id)).toEqual(['intro', 'tone', 'tokfit:kernel', THINKING_SECTION.id, EXECUTION_SECTION.id,
      'tokfit:feedback'])
    expect(sections.at(-1)).toEqual({ id: 'tokfit:feedback', text: FEEDBACK, scope: 'session' })
  })

  test('plan sans consigne de retour (client non admin) : aucune section de plus', async ($, on) => {
    world(on, connected())
    const ids = (await $.prompt.compose(COMPOSE)).sections.map(section => section.id)
    expect(ids).not.toContain('tokfit:feedback')
  })
})
