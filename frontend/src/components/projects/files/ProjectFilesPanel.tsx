import { useEffect, useRef, useState } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import type { ViewerLinkState } from '../../viewer/viewerLink';
import type { ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { Loader2 } from 'lucide-react';
import type { ProjectItemOut, ProjectSection, ProjectTreeResponse } from '../../../api/client';
import { CollapsibleHeader } from './CollapsibleHeader';
import { ItemRow } from './ItemRow';
import { SectionBlock } from './SectionBlock';
import type { DerivedOption } from './RevisionBlock';
import { useFileActions } from './useFileActions';
import { PrintRevisionFlow } from '../print/PrintRevisionFlow';
import type { FileActions } from './useFileActions';
import { ENABLED_SECTIONS, SECTION_LABEL_KEYS, SECTION_ORDER, isSectionEnabled } from './filesUi';
import { useDerivedOptions } from './useDerivedOptions';
import { useProjectTree } from '../projectQueries';
import { catalogKeys } from '../catalog/useProjectCatalog';
import { focusRingCls } from '../../formStyles';

/** `placeholder` shows until the tree is loaded (the catalog pane's skeleton); a spinner by default.
 *  A failed read shows an error with a retry. */
export function ProjectFilesPanel({
  projectId,
  placeholder,
  autoOpen = null,
  onAutoOpened,
}: {
  projectId: number;
  placeholder?: ReactNode;
  /** A copied link (`?file=<item>&tab=`): open that item's viewer once the tree is here. */
  autoOpen?: { itemId: number; tab: 'model' | 'toolpath'; state?: ViewerLinkState | null } | null;
  onAutoOpened?: () => void;
}) {
  const { t } = useTranslation();
  const actions = useFileActions(projectId);
  // While a revision slices, the tree is polled so its card turns Sliced / Slice failed by itself.
  const { data: tree, isError, refetch, isFetching } = useProjectTree(projectId, { refetchInterval: (query) => (anySlicing(query.state.data) ? 3000 : false) });
  const derivedOptions = useDerivedOptions(projectId);
  // A slice landing (or failing) changes the catalog row's recommended file and counts too.
  const queryClient = useQueryClient();
  const slicing = anySlicing(tree);
  const wasSlicing = useRef(slicing);
  useEffect(() => {
    if (wasSlicing.current && !slicing) void queryClient.invalidateQueries({ queryKey: catalogKeys.all() });
    wasSlicing.current = slicing;
  }, [slicing, queryClient]);

  if (!tree && isError) {
    return (
      <div role="alert" className="flex flex-wrap items-center gap-3 rounded-xl border border-bambu-dark-tertiary bg-bambu-dark-secondary p-4 text-sm text-red-400">
        <span>{t('common.errorLoading')}</span>
        <button type="button" onClick={() => void refetch()} disabled={isFetching}
          className={`rounded-lg px-2 py-1 text-bambu-green hover:bg-bambu-dark-tertiary disabled:opacity-50 ${focusRingCls}`}>
          {t('common.retry')}
        </button>
      </div>
    );
  }
  if (!tree) {
    return placeholder ?? (
      <div role="status" aria-label={t('common.loading')} className="flex items-center justify-center py-8">
        <Loader2 className="h-6 w-6 animate-spin text-bambu-green" aria-hidden />
      </div>
    );
  }
  const bySection = new Map(tree.sections.map((s) => [s.section, s.items]));
  // Projects hold printing files only for now: only the enabled sections are shown;
  // items left in a disabled one stay reachable under "Older files".
  const legacy = SECTION_ORDER.filter((section) => !isSectionEnabled(section))
    .map((section) => ({ section, items: bySection.get(section) ?? [] }))
    .filter((s) => s.items.length > 0);
  return (
    <div className="space-y-3">
      {ENABLED_SECTIONS.map((section) => (
        <SectionBlock key={section} section={section} items={bySection.get(section) ?? []} actions={actions} autoOpen={autoOpen} onAutoOpened={onAutoOpened} />
      ))}
      {legacy.length > 0 && <OlderFiles sections={legacy} derivedOptions={derivedOptions} actions={actions} />}
      {actions.reslice.printNext && (
        <PrintRevisionFlow
          key={actions.reslice.printNext.file.id}
          projectId={projectId}
          file={actions.reslice.printNext.file}
          initialTaskId={actions.reslice.printNext.taskId}
          onClose={actions.reslice.clearPrintNext}
        />
      )}
    </div>
  );
}

function anySlicing(tree: ProjectTreeResponse | undefined): boolean {
  return !!tree?.sections.some((s) => s.items.some((i) => i.revisions.some((r) => r.slice_status === 'slicing')));
}

/** Items still in a disabled section, collapsed by default and read-only except delete. */
function OlderFiles({
  sections,
  derivedOptions,
  actions,
}: {
  sections: { section: ProjectSection; items: ProjectItemOut[] }[];
  derivedOptions: DerivedOption[];
  actions: FileActions;
}) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  const count = sections.reduce((n, s) => n + s.items.length, 0);
  return (
    <section data-testid="older-files" className="rounded-xl border border-bambu-dark-tertiary bg-bambu-dark-secondary">
      <div className="p-2">
        <h3 className="text-sm font-semibold text-white">
          <CollapsibleHeader open={open} onToggle={() => setOpen((o) => !o)} label={t('projectsPdm.files.otherSections')} count={count} />
        </h3>
      </div>
      {open && (
        <div className="animate-rise-sm space-y-3 px-2 pb-2">
          {sections.map((s) => (
            <div key={s.section} className="space-y-2">
              <h4 className="px-1 text-xs font-semibold uppercase tracking-wide text-bambu-gray">{t(SECTION_LABEL_KEYS[s.section])}</h4>
              <ul className="space-y-2">
                {s.items.map((item) => <ItemRow key={item.id} item={item} derivedOptions={derivedOptions} actions={actions} />)}
              </ul>
            </div>
          ))}
        </div>
      )}
    </section>
  );
}
