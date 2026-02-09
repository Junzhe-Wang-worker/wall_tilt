import { cloneDeep } from 'lodash-es'
import api from '@/api'
import { basePermissions } from '@/settings'

/**
 * 用户信息：维持原模板逻辑，方便登录头部头像之类正常工作
 */
export async function getUserInfo() {
  const res = await api.getUser()
  const { id, username, profile, roles, currentRole } = res.data || {}
  return {
    id,
    username,
    avatar: profile?.avatar,
    nickName: profile?.nickName,
    gender: profile?.gender,
    address: profile?.address,
    email: profile?.email,
    roles,
    currentRole,
  }
}

/**
 * 菜单 / 权限：
 * 只返回本地定义的 basePermissions，
 * 完全忽略后端返回的「基础功能 / 业务示例 / 系统管理」那一大堆。
 */
export async function getPermissions() {
  return cloneDeep(basePermissions)
}
