import { lazy } from 'react'
import { Newspaper } from 'lucide-react'
import type { FrontendExtension } from '@/extensions/types'

const NewsPage = lazy(() => import('./Page').then(module => ({ default: module.NewsPage })))
const StockNewsTab = lazy(() => import('./StockNewsTab').then(module => ({ default: module.StockNewsTab })))

const extension: FrontendExtension = {
  id: 'official.news',
  apiVersion: 1,
  routes: [{ id: 'news', path: '/news', component: NewsPage }],
  navigation: [{ id: 'news', routeId: 'news', label: '资讯', icon: Newspaper }],
  slots: [
    {
      name: 'stock-preview.tabs',
      id: 'eltdx-stock-news',
      label: '新闻/公告',
      order: 30,
      component: StockNewsTab,
    },
  ],
}

export default extension
