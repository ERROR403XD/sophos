import axios from 'axios'

export const api = axios.create({ baseURL: '/api', timeout: 60000 })

export function errText(e) {
  const d = e?.response?.data
  return d?.message || d?.detail?.message || e?.message || String(e)
}
