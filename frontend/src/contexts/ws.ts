/**
 * WebSocket context object, hook and message types.
 *
 * Separate from `WSContext.tsx` so that file exports only the provider
 * component, which is what Vite's fast refresh needs to hot-swap it.
 */
import { createContext, useContext } from 'react'

export interface WSSignalMessage {
  type: 'signal' | 'signal_replay'
  signal_id: string
  topic_id: string
  cluster_id: string | null
  signal_type: string
  description?: string
  severity?: string
  created_at: string
}

export type WSMessage = WSSignalMessage | { type: 'ping' }

/**
 * Close codes the API sends on the signal socket (routes/signals.py).
 * An invalid, expired or revoked token means the analyst must sign in again.
 * No organisation means the socket will never carry signals.
 * Reconnecting helps with none of them. Issue #87.
 */
export const WS_CLOSE_TOKEN_INVALID = 4001
export const WS_CLOSE_TOKEN_EXPIRED = 4002
export const WS_CLOSE_NO_ORG = 4003
export const WS_CLOSE_TOKEN_REVOKED = 4004

const SIGN_OUT_CLOSE_CODES: ReadonlySet<number> = new Set([
  WS_CLOSE_TOKEN_INVALID,
  WS_CLOSE_TOKEN_EXPIRED,
  WS_CLOSE_TOKEN_REVOKED,
])

/** What the workbench does when the server closes the signal socket. */
export function actionForClose(code: number): 'sign-out' | 'stop' | 'reconnect' {
  if (SIGN_OUT_CLOSE_CODES.has(code)) return 'sign-out'
  if (code === WS_CLOSE_NO_ORG) return 'stop'
  return 'reconnect'
}

export type MessageHandler = (msg: WSSignalMessage) => void

export interface WSContextValue {
  subscribe: (handler: MessageHandler) => () => void
  status: 'connected' | 'disconnected' | 'connecting'
}

export const WSContext = createContext<WSContextValue | null>(null)

export function useWS() {
  const ctx = useContext(WSContext)
  if (!ctx) throw new Error('useWS must be inside WSProvider')
  return ctx
}
