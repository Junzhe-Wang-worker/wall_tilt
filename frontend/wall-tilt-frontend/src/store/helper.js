import { cloneDeep } from 'lodash-es'
import api from '@/api'

/**
 * 用户信息：保持原模板逻辑不动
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
 * ⚠ 完全不再使用后端 getRolePermissions，也不依赖 settings.js，
 * 只保留一个「墙体倾斜监测」菜单。
 */
const LOCAL_MENU = [
  {
    code: 'WallTiltMonitor',
    name: '墙体倾斜监测',
    type: 'MENU',
    icon: 'i-mdi:chart-line-variant',
    path: '/tilt-monitor',
    order: 1,
    enable: true,
    show: true,
  },
]

export async function getPermissions() {
  // 返回我们自己的唯一菜单
  return cloneDeep(LOCAL_MENU)
}
