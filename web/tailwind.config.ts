import type { Config } from 'tailwindcss'

export default {
  content: ['./index.html', './src/**/*.{vue,js,ts,jsx,tsx}'],
  theme: {
    extend: {
      colors: {
        velvet: {
          bg: '#0D0A0E',
          card: '#120D14',
          card2: '#17111A',
          line: '#3A2A30',
          soft: '#2A1F25',
        },
        ink: {
          DEFAULT: '#EDE6E3',
          muted: '#9C8F93',
          dim: '#8A7A80',
        },
        velvetred: {
          DEFAULT: '#E0435F',
          deep: '#5A2230',
          bg: '#2A1218',
        },
        tealish: {
          DEFAULT: '#5FB3BF',
          bg: '#173036',
        },
        goldish: {
          DEFAULT: '#E8B54A',
          bg: '#2A2119',
        },
        btnline: '#6A5058',
      },
      boxShadow: {
        popover: '0 8px 24px rgba(0, 0, 0, 0.45)',
      },
      fontFamily: {
        mono: ['IBM Plex Mono', 'Consolas', 'ui-monospace', 'SFMono-Regular', 'monospace'],
        sans: ['Microsoft YaHei', 'PingFang SC', 'Noto Sans SC', 'Inter', 'system-ui', 'sans-serif'],
        serif: ['Noto Serif SC', 'Songti SC', 'SimSun', 'serif'],
        display: ['Playfair Display', 'Georgia', 'serif'],
        tw: ['Special Elite', 'Courier New', 'monospace'],
      },
    },
  },
  plugins: [],
} satisfies Config
