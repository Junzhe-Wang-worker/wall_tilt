/**********************************
 * Simplified settings for wall-tilt project
 **********************************/

// 默认布局
export const defaultLayout = 'normal'

// 默认主题主色
export const defaultPrimaryColor = '#316C72'

// 控制 LayoutSetting 组件是否可见
export const layoutSettingVisible = true

// Naive UI 主题覆写（简单只配主色，够用）
export const naiveThemeOverrides = {
  common: {
    primaryColor: defaultPrimaryColor,
    primaryColorHover: '#3a8087',
    primaryColorPressed: '#25474d',
    primaryColorSuppl: '#3a8087',
  },
}

/**
 * basePermissions：本地内置菜单
 *
 * ⚠ 现在只保留 1 个菜单：
 *   - 「墙体倾斜监测」 -> /tilt-monitor
 */
export const basePermissions = [
  {
    code: 'WallTiltMonitor',
    name: '墙体倾斜监测',
    type: 'MENU',
    icon: 'i-mdi:chart-line-variant',
    path: '/tilt-monitor',
    order: 10,
    enable: true,
    show: true,
  },
]
