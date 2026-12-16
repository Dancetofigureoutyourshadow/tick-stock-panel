import type { FrontendExtension } from '@/extensions/types'
import { StSyncCard } from './StSyncCard'

const extension: FrontendExtension = {
  id: 'official.st-sync',
  apiVersion: 1,
  slots: [
    {
      name: 'data.cards',
      id: 'st-history-card',
      order: 100,
      component: StSyncCard,
    },
  ],
}

export default extension
