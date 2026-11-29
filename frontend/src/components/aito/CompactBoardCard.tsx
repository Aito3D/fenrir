import { memo, useCallback, useMemo, useRef } from 'react';
import type { AitoProject } from '../../api/client';
import { CardView } from './CardView';
import { BoardCardActions } from './BoardCardActions';
import { useIsReverting } from '../../hooks/useRevertFlash';
import { isPlaceholder } from '../../utils/aitoOptimistic';

/** One card on the touch boards (phone and tablet): the compact CardView with
 *  the board's own footer actions, no sortable wrapper — touch boards have no
 *  drag. Memoised, with its CardView props kept stable, the same way as
 *  BoardColumn's SortableCard: a fresh closure or element per column render
 *  would re-render every card. */
export const CompactBoardCard = memo(function CompactBoardCard({
  project,
  onExpandCard,
}: {
  project: AitoProject;
  onExpandCard: (id: number) => void;
}) {
  const cardRef = useRef<HTMLDivElement | null>(null);
  const reverting = useIsReverting(project.id);
  const placeholder = isPlaceholder(project);
  const onExpand = useCallback(() => onExpandCard(project.id), [onExpandCard, project.id]);
  const actions = useMemo(() => <BoardCardActions project={project} cardRef={cardRef} />, [project]);
  return (
    <div ref={cardRef} className={reverting ? 'animate-revert-flash' : ''}>
      <CardView project={project} placeholder={placeholder} onExpand={onExpand} compact actions={actions} />
    </div>
  );
});
