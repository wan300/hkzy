import { useEffect, useRef, useState } from 'react'
import { api, useApp } from './shared'
import { streamQuestion } from './stream'
import type { Answer, Detail, Step, Turn } from './types'

const stepTitles = [
  '选择数据表与数据时效',
  '推理逻辑',
  '执行取数 SQL',
  '展示取数结果',
  '执行结束',
]

type QuestionBody = {
  question: string
  sources: string[]
  local: boolean
  branch: boolean
  session_id?: string
  turn_id?: string
  version?: number
}

type SubmissionFailure = {
  message: string
  source?: string[]
  local?: boolean
  execution?: Answer['execution']
  turn?: Turn
  interrupted?: { body: QuestionBody; retry: () => Promise<void> }
}

type Options = {
  session: Detail | null
  scope: string[]
  onStart: () => void
  onSaved: (sessionId: string, scope: string[]) => Promise<void>
  restoreDraft: (question: string) => void
}

export function useQuestionSend({
  session,
  scope,
  onStart,
  onSaved,
  restoreDraft,
}: Options) {
  const { notify } = useApp()
  const [pending, setPending] = useState<{ q: string; turn?: string } | null>(
    null,
  )
  const [steps, setSteps] = useState<Step[]>([])
  const [failure, setFailure] = useState<SubmissionFailure | null>(null)
  const control = useRef<AbortController | null>(null)

  useEffect(() => {
    return () => {
      control.current?.abort()
      control.current = null
    }
  }, [])

  async function send(
    question: string,
    turn?: Turn,
    sources = scope,
    local = false,
  ) {
    question = question.trim()
    if (control.current || !question) return
    const body = {
      question,
      sources,
      local,
      branch: !!turn && session?.turns.at(-1)?.id !== turn.id,
      session_id: session?.id,
      turn_id: turn?.id,
      version: turn?.version,
    }
    const previous = failure?.interrupted
    if (
      !turn &&
      !local &&
      previous?.body.question === question &&
      previous.body.session_id === body.session_id &&
      JSON.stringify(previous.body.sources) === JSON.stringify(sources)
    ) {
      return previous.retry()
    }
    const requestId = Array.from(crypto.getRandomValues(new Uint32Array(4)))
      .map((n) => n.toString(16).padStart(8, '0'))
      .join('')
    return submit(body, turn, requestId)
  }

  async function submit(
    body: QuestionBody,
    turn: Turn | undefined,
    requestId: string,
  ) {
    if (control.current) return
    const { question, sources } = body
    const interrupted = { body, retry: () => submit(body, turn, requestId) }
    const controller = new AbortController()
    control.current = controller
    onStart()
    setFailure(null)
    setSteps([])
    setPending({ q: question, turn: turn?.id })
    try {
      let sessionId: string
      try {
        sessionId = await streamQuestion(
          { ...body, request_id: requestId },
          controller.signal,
          (index, step) => {
            if (control.current !== controller) return
            setSteps((previous) => {
              const next: Step[] = previous.length
                ? [...previous]
                : stepTitles.map((title) => ({
                    title,
                    state: 'waiting',
                    detail: '',
                  }))
              next[index] = step
              return next
            })
          },
        )
      } catch (error) {
        if (control.current !== controller) return
        if (!controller.signal.aborted) {
          const { message, source, local, execution } =
            error as SubmissionFailure
          const uncertain =
            error instanceof TypeError ||
            (error as { retrySameRequest?: boolean }).retrySameRequest
          setFailure({
            message,
            source,
            local,
            execution,
            turn,
            interrupted: uncertain ? interrupted : undefined,
          })
          notify(message, 'error')
          restoreDraft(question)
          return
        }
        let stopped: { session_id: string | null }
        try {
          stopped = await api('/requests/' + requestId + '/stop', 'POST')
        } catch {
          if (control.current === controller) {
            restoreDraft(question)
            const message = '连接中断，可核对原请求的执行状态。'
            setFailure({ message, turn, interrupted })
            notify(message, 'error')
          }
          return
        }
        if (control.current !== controller) return
        if (!stopped.session_id) {
          notify('已停止生成')
          restoreDraft(question)
          return
        }
        sessionId = stopped.session_id
        notify('查询已完成')
      }
      if (control.current === controller) await onSaved(sessionId, sources)
    } finally {
      if (control.current === controller) {
        control.current = null
        setPending(null)
      }
    }
  }

  return {
    send,
    pending,
    steps,
    failure,
    stop: () => control.current?.abort(),
    clearFailure: () => setFailure(null),
  }
}
