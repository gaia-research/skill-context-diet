// Portable, rule-preserving Context Diet bake-off for any context file.
// This workflow proposes candidates only; it never mutates the target.
export const meta = {
  name: 'context-diet-any-size-bakeoff',
  description: 'Compare a no-op and four rule-preserving optimizations for any context file',
  phases: [
    { title: 'Inventory', detail: 'extract the complete context inventory' },
    { title: 'Compact', detail: 'generate candidate corpora' },
    { title: 'Verify', detail: 'adversarially check every inventoried item' },
    { title: 'Recommend', detail: 'select a safe candidate or the no-op control' },
  ],
}

function charCount(text) {
  return Array.from(String(text).replace(/\r\n/g, '\n')).length
}

const input = args && typeof args === 'object' ? args : {}
const FILE = typeof input.file === 'string' && input.file ? input.file : 'CLAUDE.md'
const SOURCE_TEXT = typeof input.content === 'string' && input.content.length > 0
  ? input.content
  : null
const ORIGINAL_CHARS = SOURCE_TEXT !== null
  ? charCount(SOURCE_TEXT)
  : (Number.isInteger(input.originalChars) && input.originalChars > 0 ? input.originalChars : null)
if (ORIGINAL_CHARS === null) {
  throw new Error('Pass content (source text) or a positive integer originalChars from context_diet.py --json')
}
const parsedLimit = Number(input.limit || 0)
const LIMIT = Number.isFinite(parsedLimit) && parsedLimit > 0 ? parsedLimit : null
const GOAL = typeof input.goal === 'string' && input.goal
  ? input.goal
  : 'Reduce recurring context cost without losing any inventoried knowledge'
const MIN_REDUCTION_PCT = 1

function asPercent(value, fallback = 0) {
  return typeof value === 'number' && Number.isFinite(value) ? value : fallback
}

function exactAudit(audit, items, protectedIds) {
  if (!audit || !Array.isArray(audit.verdicts)) {
    return { valid: false, reason: 'missing verdicts array', missing: [], weakened: [], protectedLoss: [] }
  }
  const expected = new Set(items.map(item => item.id))
  const seen = new Set()
  const missing = []
  const weakened = []
  const protectedLoss = new Set(Array.isArray(audit.protectedLoss) ? audit.protectedLoss : [])

  for (const v of audit.verdicts) {
    if (!v || typeof v.id !== 'string' || !expected.has(v.id) || seen.has(v.id)) {
      return {
        valid: false,
        reason: 'audit verdicts contained duplicate, unknown, or malformed item id',
        missing: [],
        weakened: [],
        protectedLoss: [...protectedLoss],
      }
    }
    seen.add(v.id)
    if (v.status === 'missing') missing.push(v.id)
    else if (v.status === 'weakened') weakened.push(v.id)
    else if (v.status !== 'present') {
      return {
        valid: false,
        reason: `invalid verdict status for ${v.id}`,
        missing: [],
        weakened: [],
        protectedLoss: [...protectedLoss],
      }
    }
    if (protectedIds.has(v.id) && (v.status !== 'present' || v.inlineProtectedOk !== true)) {
      protectedLoss.add(v.id)
    }
  }

  if (seen.size !== expected.size) {
    return {
      valid: false,
      reason: `incomplete audit (${seen.size}/${expected.size} items classified)`,
      missing,
      weakened,
      protectedLoss: [...protectedLoss],
    }
  }
  return { valid: true, reason: null, missing, weakened, protectedLoss: [...protectedLoss] }
}

phase('Inventory')
const sourceBlock = SOURCE_TEXT !== null
  ? `\n\n<SOURCE_TEXT>\n${SOURCE_TEXT}\n</SOURCE_TEXT>`
  : ''
const inventory = await agent(
  `Read ${FILE} fully${SOURCE_TEXT !== null ? ' (exact source provided below)' : ''}. Extract an exhaustive atomic inventory of
all directives, invariants, operational facts, exact literals, procedures, prohibitions, dated state,
and rationale. Each item needs a stable id, kind, text, and protected boolean. Mark CI-enforced,
incident-codified, safety, authorization, explicit user-preference, and routing items protected.
Estimate the irreducible protected inline floor. This is the normal rule-preserving compaction path:
intentional rule loss belongs to guided ablation instead. User goal: ${GOAL}${sourceBlock}`,
  {
    label: 'inventory',
    phase: 'Inventory',
    effort: 'high',
    schema: {
      type: 'object',
      required: ['protectedFloorChars', 'items'],
      properties: {
        protectedFloorChars: { type: 'integer' },
        items: {
          type: 'array',
          items: {
            type: 'object',
            required: ['id', 'kind', 'text', 'protected'],
            properties: {
              id: { type: 'string' },
              kind: { type: 'string' },
              text: { type: 'string' },
              protected: { type: 'boolean' },
            },
          },
        },
      },
    },
  },
)

if (!inventory || !Array.isArray(inventory.items) || inventory.items.length === 0) {
  throw new Error('Inventory returned zero items; cannot run rule-preserving audit')
}

const seenInventoryIds = new Set()
for (const item of inventory.items) {
  if (!item || typeof item.id !== 'string' || !item.id.trim() || seenInventoryIds.has(item.id)) {
    throw new Error(`Invalid or duplicate inventory item id: ${item && item.id}`)
  }
  seenInventoryIds.add(item.id)
}

const itemList = inventory.items.map(item =>
  `[${item.id}]${item.protected ? ' PROTECTED' : ''} (${item.kind}) ${item.text}`,
).join('\n')
const protectedIds = new Set(inventory.items.filter(item => item.protected).map(item => item.id))
const totalItems = inventory.items.length

const strategies = [
  ['condense', 'Condense in place', 'Remove padding and repetition while keeping all knowledge inline.'],
  ['externalize', 'Externalize and link', 'Move low-frequency non-protected detail one hop away; keep every PROTECTED item invariant inline and leave a concise routing stub.'],
  ['telegraphic', 'Telegraphic', 'Use terse wording while preserving every rule and exact literal.'],
  ['hybrid', 'Hybrid', 'Condense common material and externalize non-protected detail while keeping every PROTECTED item invariant inline, without retiring any item.'],
]

phase('Compact')
const generated = await parallel(strategies.map(([key, title, instructions]) => () => agent(
  `Propose a complete rewrite of ${FILE}; do not edit files. Strategy: ${instructions}
Goal: ${GOAL}. ${LIMIT ? `Hard limit: ${LIMIT}.` : 'No hard limit was supplied; optimize recurring cost.'}
Protected floor: ${inventory.protectedFloorChars} characters.
INVENTORY:\n${itemList}
Every PROTECTED item must retain its load-bearing invariant inline in the primary file (never move a
protected safety, authorization, or routing constraint solely to a linked file). Every non-protected
item must remain recoverable from the primary file plus resolvable one-hop linked files. Do not
retire or delete a rule; intentional rule loss must use guided ablation. Return the primary file,
linked files, and a short approach.`,
  {
    label: `compact:${key}`,
    phase: 'Compact',
    effort: 'high',
    schema: {
      type: 'object',
      required: ['primary', 'linkedFiles', 'approach'],
      properties: {
        primary: { type: 'string' },
        approach: { type: 'string' },
        linkedFiles: {
          type: 'array',
          items: {
            type: 'object',
            required: ['path', 'content'],
            properties: { path: { type: 'string' }, content: { type: 'string' } },
          },
        },
      },
    },
  },
).then(out => out ? { key, title, out } : null)))

const candidates = [
  {
    key: 'noop',
    title: 'No change',
    out: { primary: null, linkedFiles: [], approach: 'Retain the original corpus.' },
  },
  ...generated.filter(Boolean),
]

phase('Verify')
const audited = await parallel(candidates.map(candidate => () => {
  if (candidate.key === 'noop') return Promise.resolve({
    candidate,
    auditValid: true,
    auditError: null,
    missing: [],
    weakened: [],
    protectedLoss: [],
    inlineRetention: 100,
    corpusRetention: 100,
    retrievalHops: 0,
    diffComplexity: 0,
    chars: ORIGINAL_CHARS,
  })
  return agent(
    `Adversarially audit the ${candidate.title} candidate. Classify EVERY inventory item ID exactly
once in verdicts with status 'present', 'weakened', or 'missing'. Default to weakened or missing
when an item is not clearly recoverable. A linked file counts for non-protected detail only when the
primary file gives a resolvable one-hop route. For PROTECTED items, set inlineProtectedOk=true only
when the load-bearing invariant itself remains inline in PRIMARY CANDIDATE (a link alone is false).
Score inline and total-corpus retention from 0 to 100. Count retrieval hops and diff complexity.
INVENTORY:\n${itemList}\nPRIMARY CANDIDATE:\n${candidate.out.primary}
${candidate.out.linkedFiles.map(file => `\nLINKED ${file.path}:\n${file.content}`).join('\n')}`,
    {
      label: `verify:${candidate.key}`,
      phase: 'Verify',
      effort: 'high',
      schema: {
        type: 'object',
        required: ['verdicts', 'protectedLoss', 'inlineRetention',
          'corpusRetention', 'retrievalHops', 'diffComplexity'],
        properties: {
          verdicts: {
            type: 'array',
            items: {
              type: 'object',
              required: ['id', 'status', 'inlineProtectedOk'],
              properties: {
                id: { type: 'string' },
                status: { type: 'string', enum: ['present', 'weakened', 'missing'] },
                inlineProtectedOk: { type: 'boolean' },
                reason: { type: 'string' },
              },
            },
          },
          protectedLoss: { type: 'array', items: { type: 'string' } },
          inlineRetention: { type: 'number' },
          corpusRetention: { type: 'number' },
          retrievalHops: { type: 'integer' },
          diffComplexity: { type: 'number' },
        },
      },
    },
  ).then(audit => {
    if (!audit) return null
    const checked = exactAudit(audit, inventory.items, protectedIds)
    return {
      candidate,
      auditValid: checked.valid,
      auditError: checked.reason,
      missing: checked.missing,
      weakened: checked.weakened,
      protectedLoss: checked.protectedLoss,
      inlineRetention: audit.inlineRetention,
      corpusRetention: audit.corpusRetention,
      retrievalHops: audit.retrievalHops,
      diffComplexity: audit.diffComplexity,
      chars: charCount(candidate.out.primary),
    }
  })
}))

const results = audited.filter(Boolean).map(result => {
  const lost = new Set([...result.missing, ...result.weakened])
  const underLimit = !LIMIT || result.chars <= LIMIT
  const qualified = result.auditValid && lost.size === 0 && result.protectedLoss.length === 0 && underLimit
  const reduction = ORIGINAL_CHARS - result.chars
  return {
    key: result.candidate.key,
    title: result.candidate.title,
    approach: result.candidate.out.approach,
    charCount: result.chars,
    reduction,
    rawReductionPct: ORIGINAL_CHARS ? (reduction / ORIGINAL_CHARS) * 100 : 0,
    reductionPct: ORIGINAL_CHARS
      ? +((reduction / ORIGINAL_CHARS) * 100).toFixed(1)
      : 0,
    underLimit,
    underTarget: underLimit,
    auditValid: result.auditValid,
    auditError: result.auditError,
    faithfulness: !result.auditValid
      ? 0
      : (totalItems ? +(((totalItems - lost.size) / totalItems) * 100).toFixed(1) : 100),
    inlineRetention: asPercent(result.inlineRetention),
    corpusRetention: asPercent(result.corpusRetention),
    retrievalHops: result.retrievalHops,
    diffComplexity: asPercent(result.diffComplexity),
    missing: result.missing,
    weakened: result.weakened,
    protectedLoss: result.protectedLoss,
    qualified,
    linkedFiles: result.candidate.out.linkedFiles,
    primary: result.candidate.out.primary,
  }
})

phase('Recommend')
const noOp = results.find(result => result.key === 'noop')
const safeChanges = results
  .filter(result => result.key !== 'noop' && result.qualified &&
    result.rawReductionPct >= MIN_REDUCTION_PCT)
  .sort((a, b) =>
    b.reduction - a.reduction ||
    a.retrievalHops - b.retrievalHops ||
    a.diffComplexity - b.diffComplexity)
const winner = safeChanges[0] || (noOp && noOp.qualified ? noOp : null)

for (const result of results) {
  log(`${result.title}: ${result.charCount} chars (-${result.reductionPct}%), ` +
    `faithfulness ${result.faithfulness}%, ${result.qualified ? 'QUALIFIED' : 'DISQUALIFIED'}`)
}
if (winner) log(`RECOMMENDATION → ${winner.title} @ ${winner.charCount} chars`)
else log('RECOMMENDATION → none (no candidate met the supplied limit cleanly)')

return {
  file: FILE,
  goal: GOAL,
  limit: LIMIT,
  inventory: {
    total: totalItems,
    protected: protectedIds.size,
    protectedFloorChars: inventory.protectedFloorChars,
  },
  originalChars: ORIGINAL_CHARS,
  comparison: results.map(({ primary, linkedFiles, rawReductionPct, ...summary }) => summary),
  winnerKey: winner ? winner.key : null,
  winner: winner ? {
    key: winner.key,
    title: winner.title,
    charCount: winner.charCount,
    faithfulness: winner.faithfulness,
    reductionPct: winner.reductionPct,
    claudeMd: winner.primary,
    newFiles: winner.linkedFiles,
  } : null,
}
