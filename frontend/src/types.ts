export type Config = {
  greeting: boolean
  suggest: boolean
  tts: boolean
  stt: boolean
  model: boolean
  hot: boolean
  intro: string
  starters: string[]
  threshold: number
}
export type Source = {
  id: string
  name: string
  group: string
  topic: string
  fields: string[]
  coverage: string
  description: string
}
export type Step = {
  title: string
  state: 'waiting' | 'running' | 'done' | 'error'
  detail: string
}
export type Stat = {
  column: string
  additive?: boolean
  total: number
  mean: number
  max: number
  min: number
  max_label: string | number
  min_label: string | number
}
export type ChartKind = 'bar' | 'line' | 'horizontal' | 'pie'
export type Answer = {
  filter_labels?: string[]
  period_label?: string
  criteria?: string[]
  scope?: string[]
  effective_question?: string
  total_rows?: number
  kind?: 'text' | 'query'
  title?: string
  cards?: { label: string; value: string; detail?: string }[]
  sql: string
  columns: string[]
  rows: (string | number | null)[][]
  stats: Stat[]
  chart: ChartKind
  chart_reason: string
  findings: string[]
  followups: string[]
  steps: Step[]
  model: string
  execution?: {
    configured_model: string
    plan_source: string
    summary_source: string
    repairs: number
    query_ms: number
    calls: {
      stage: 'sql' | 'summary'
      status: 'ok' | 'error'
      requested_model: string
      response_model?: string | null
      tokens: number | null
      effort: 'default' | 'high'
      elapsed_ms: number
    }[]
  }
  elapsed_ms: number
  tokens: number | null
  created_at: string
  sources: string[]
}
export type Turn = {
  id: string
  question: string
  answer_id: string
  version: number
  feedback?: { status: string; category: string; remark: string }
  answer: Answer
}
export type Session = {
  id: string
  title: string
  is_pinned: number
  user_name: string
  created_at: string
  updated_at: string
  message_count: number
  feedback_count: number
}
export type SessionPage = { items: Session[]; total: number }
export type Detail = Pick<Session, 'id' | 'title' | 'user_name'> & {
  scope?: string[] | null
  next_before?: string | null
  turns: Turn[]
}
export type Feedback = {
  id: string
  user_name: string
  question: string
  category: string
  reason: string
  remark: string
  status: string
  created_at: string
  ai_reply_snapshot: Answer
  proposal?: {
    author: string
    sql: string
    logic: string
    category: string
  } | null
  sql_snapshot: string
}
type FeedbackSummary = Pick<
  Feedback,
  'id' | 'user_name' | 'question' | 'created_at' | 'status'
>
export type FeedbackPage = { total: number; items: FeedbackSummary[] }
export type Model = {
  id: string
  name: string
  model_name: string
  key_mask: string
  base_url: string
  is_active: number
  is_default: number
}
export type Quick = { hot: string[]; favorites: string[] }
