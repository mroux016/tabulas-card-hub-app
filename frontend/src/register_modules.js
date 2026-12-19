import { useNavHistory } from './components/useNavHistory.js';
import { CardIdentityEditor } from './components/CardIdentityEditor.jsx';
import { AttributeAuditWorkspace } from './components/AttributeAuditWorkspace.jsx';
import { RedundantSubsetsWorkspace } from './components/RedundantSubsetsWorkspace.jsx';
import { RefCardImage } from './components/RefCardImage.jsx';

if (typeof window !== 'undefined') {
  window.__TABULAS_MODULES__ = Object.assign(
    {},
    window.__TABULAS_MODULES__ || {},
    {
      useNavHistory,
      CardIdentityEditor,
      AttributeAuditWorkspace,
      RedundantSubsetsWorkspace,
      RefCardImage,
    }
  );
}
