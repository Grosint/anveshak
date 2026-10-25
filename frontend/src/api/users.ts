import api from './client'
import type { components } from './generated/schema'

/** A role this tab can give a user. Nothing grants super-admin through the API. */
export type AssignableRole = components['schemas']['UpdateRoleRequest']['role']

/** Every role a user can hold, as the users table CHECK constraint lists them. */
export type UserRole = AssignableRole | 'super-admin'

export interface User {
  id: string
  username: string
  role: UserRole
  org_id?: string
  created_at: string
  updated_at: string
}

export interface CreateUserPayload {
  username: string
  password: string
  role: AssignableRole
  org_id?: string
}

export const usersApi = {
  list: () =>
    api.get<User[]>('/api/v1/users').then((r) => r.data),

  create: (payload: CreateUserPayload) =>
    api.post<{ user_id: string }>('/api/v1/users', payload).then((r) => r.data),

  delete: (userId: string) =>
    api.delete<{ deleted: boolean }>(`/api/v1/users/${userId}`).then((r) => r.data),

  updateRole: (userId: string, role: AssignableRole) =>
    api.patch<{ user_id: string; role: string }>(
      `/api/v1/users/${userId}/role`, { role },
    ).then((r) => r.data),
}
