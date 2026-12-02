import { useEffect, useRef, useState } from 'react'
import type { Answer } from './types'
import { statLines } from './Answer'
import { useApp } from './shared'

interface Recognition {
  lang: string
  interimResults: boolean
  continuous: boolean
  start: () => void
  stop: () => void
  abort: () => void
  onresult:
    | ((e: { results: ArrayLike<ArrayLike<{ transcript: string }>> }) => void)
    | null
  onerror: ((e: { error: string }) => void) | null
  onend: (() => void) | null
}
export function useSpeech(fill: (v: string) => void) {
  const { notify, cfg } = useApp(),
    rec = useRef<Recognition | null>(null),
    utter = useRef<SpeechSynthesisUtterance | null>(null),
    [recording, setRecording] = useState(false),
    [playing, setPlaying] = useState('')
  function stopMic() {
    const r = rec.current
    if (r) {
      rec.current = null
      r.onresult = null
      r.onend = null
      r.onerror = null
      r.abort()
    }
    setRecording(false)
  }
  function stopVoice() {
    utter.current = null
    window.speechSynthesis?.cancel()
    setPlaying('')
  }
  useEffect(
    () => () => {
      stopMic()
      stopVoice()
    },
    [],
  )
  useEffect(() => {
    if (!cfg.stt) stopMic()
    if (!cfg.tts) stopVoice()
  }, [cfg.stt, cfg.tts])
  function mic(base: string) {
    if (rec.current) {
      rec.current.stop()
      return
    }
    const w = window as Window & {
      SpeechRecognition?: new () => Recognition
      webkitSpeechRecognition?: new () => Recognition
    }
    const Recognizer = w.SpeechRecognition || w.webkitSpeechRecognition
    if (!Recognizer) {
      notify(
        '当前浏览器不支持语音识别，请使用支持中文语音输入的浏览器。',
        'warning',
      )
      return
    }
    const r = new Recognizer()
    rec.current = r
    r.lang = 'zh-CN'
    r.interimResults = true
    r.continuous = false
    r.onresult = (e) =>
      fill(
        base +
          Array.from(e.results)
            .map((v) => v[0].transcript)
            .join(''),
      )
    r.onerror = (e) =>
      notify(
        ['not-allowed', 'service-not-allowed'].includes(e.error)
          ? '麦克风权限被拒绝，请在浏览器中允许访问。'
          : '语音识别失败：' + e.error,
        'warning',
      )
    r.onend = () => {
      rec.current = null
      setRecording(false)
    }
    try {
      stopVoice()
      r.start()
      setRecording(true)
    } catch {
      stopMic()
      notify('无法启动麦克风，请检查权限和安全连接。', 'warning')
    }
  }
  function speak(id: string, a: Answer) {
    stopVoice()
    if (id === playing) return
    if (!window.speechSynthesis) {
      notify('当前浏览器不支持语音播报。', 'warning')
      return
    }
    const u = new SpeechSynthesisUtterance(
      [
        ...(a.cards ?? []).map((c) =>
          [c.label, c.value, c.detail].filter(Boolean).join('，'),
        ),
        ...a.findings,
        ...(a.cards?.length ? [] : statLines(a)),
      ].join('。'),
    )
    u.lang = 'zh-CN'
    utter.current = u
    u.onend = () => {
      if (utter.current === u) setPlaying('')
    }
    u.onerror = (e) => {
      if (utter.current === u) {
        setPlaying('')
        notify('语音播报未完成：' + e.error, 'warning')
      }
    }
    setPlaying(id)
    window.speechSynthesis.speak(u)
  }
  return { mic, recording, stopMic, speak, playing, stopVoice }
}
