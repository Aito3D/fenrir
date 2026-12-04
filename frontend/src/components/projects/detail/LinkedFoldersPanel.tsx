import { Link } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { ChevronRight, FileBox, FolderOpen, Loader2, Printer } from 'lucide-react';
import { api } from '../../../api/client';
import type { LibraryFileListItem, LibraryFolder } from '../../../api/client';
import { isSlicedLibraryFile } from '../../../utils/libraryFiles';
import { fileTypeBadgeTone } from '../files/fileTypeBadge';
import { ProjectPanel } from './ProjectPanel';
import { FileProgressBadge } from './FileProgressBadge';
import { NO_COUNTS, matchesFileFilter, type FileCounts, type FileFilter } from '../../../utils/projectFileProgress';

const BADGE_CLS: Record<ReturnType<typeof fileTypeBadgeTone>, string> = {
  source: 'bg-bambu-green/20 text-bambu-green',
  sliced: 'bg-blue-100 dark:bg-blue-500/20 text-blue-700 dark:text-blue-400',
  other: 'bg-bambu-gray/20 text-bambu-gray',
};

/** Linked File Manager folders with their printable files: each folder links to
 *  the File Manager, each sliced file shows its progress and a Print button. */
export function LinkedFoldersPanel({
  folders,
  filesByFolder,
  filesLoading,
  progressByFileId,
  targetSets,
  fileFilters,
  activeFileFilter,
  onFileFilter,
  onPrint,
}: {
  folders: LibraryFolder[];
  filesByFolder: Map<number, LibraryFileListItem[]>;
  filesLoading: boolean;
  progressByFileId: Map<number, FileCounts>;
  targetSets: number | null;
  /** Print status filters (#1897) with how many printable files each shows; empty hides the row. */
  fileFilters: { filter: FileFilter; count: number }[];
  activeFileFilter: FileFilter;
  onFileFilter: (filter: FileFilter) => void;
  onPrint: (file: LibraryFileListItem) => void;
}) {
  const { t } = useTranslation();
  return (
    <ProjectPanel
      icon={FolderOpen}
      title={t('projectDetail.details.linkedFolders')}
      count={folders.length}
      testId="project-linked-folders"
    >
      <p className="text-xs text-bambu-gray mb-3">
        <Link to="/files" className="text-bambu-green hover:underline">
          {t('projectDetail.files.linkFolders')}
        </Link>
        {' '}{t('projectDetail.files.forQuickAccess')}
      </p>
      {/* Print status filter (#1897), over the printable files */}
      {fileFilters.length > 0 && (
        <div className="flex flex-wrap gap-1 mb-3" role="group" aria-label={t('projectDetail.files.filter.label')}>
          {fileFilters.map(({ filter, count }) => {
            const active = filter === activeFileFilter;
            return (
              <button
                key={filter}
                type="button"
                aria-pressed={active}
                onClick={() => onFileFilter(filter)}
                className={`text-xs px-2 py-1 rounded-full transition-colors ${
                  active ? 'bg-bambu-green text-white' : 'bg-bambu-dark text-bambu-gray hover:text-white'
                }`}
              >
                {t(`projectDetail.files.filter.${filter}`)}
                <span className="ml-1 opacity-70">{count}</span>
              </button>
            );
          })}
        </div>
      )}
      <div className="space-y-4">
        {folders.map((folder) => {
          const folderFiles = filesByFolder.get(folder.id) ?? [];
          const files =
            activeFileFilter === 'all'
              ? folderFiles
              : folderFiles.filter(
                  (f) =>
                    isSlicedLibraryFile(f) &&
                    matchesFileFilter(progressByFileId.get(f.id) ?? NO_COUNTS, targetSets, activeFileFilter),
                );
          return (
            <div key={folder.id}>
              {/* Folder header — links to File Manager */}
              <Link
                to={`/files?folder=${folder.id}`}
                className="flex items-center justify-between p-3 bg-bambu-dark rounded-lg hover:bg-bambu-dark-tertiary transition-colors mb-2"
              >
                <div className="flex items-center gap-3 min-w-0">
                  <FolderOpen className="w-5 h-5 text-bambu-green shrink-0" />
                  <div className="min-w-0">
                    <p className="text-sm text-white truncate">{folder.name}</p>
                    <p className="text-xs text-bambu-gray">
                      {t('projectDetail.files.fileCount', { count: folder.file_count })}
                    </p>
                  </div>
                </div>
                <ChevronRight className="w-4 h-4 text-bambu-gray shrink-0" />
              </Link>

              {/* File list within the folder */}
              {filesLoading ? (
                <div className="flex items-center gap-2 px-3 py-2 text-bambu-gray text-sm">
                  <Loader2 className="w-4 h-4 animate-spin" />
                </div>
              ) : files.length === 0 ? (
                <p className="text-bambu-gray/60 text-xs italic px-3">
                  {folderFiles.length > 0 ? t('projectDetail.files.noMatch') : t('projectDetail.files.noFiles')}
                </p>
              ) : (
                <div className="space-y-1 pl-3">
                  {files.map((file) => {
                    const printable = isSlicedLibraryFile(file);
                    return (
                      <div
                        key={file.id}
                        className="flex items-center gap-3 p-2 rounded-lg hover:bg-bambu-dark-tertiary transition-colors"
                      >
                        {/* Thumbnail */}
                        <div className="w-10 h-10 shrink-0 rounded bg-bambu-dark overflow-hidden flex items-center justify-center">
                          {file.thumbnail_path ? (
                            <img
                              src={api.getLibraryFileThumbnailUrl(file.id)}
                              alt={file.print_name || file.filename}
                              className="w-full h-full object-cover brightness-125 contrast-110"
                            />
                          ) : (
                            <FileBox className="w-5 h-5 text-bambu-gray/40" />
                          )}
                        </div>

                        {/* Name + type badge */}
                        <div className="flex-1 min-w-0">
                          <p className="text-sm text-white truncate" title={file.print_name || file.filename}>
                            {file.print_name || file.filename}
                          </p>
                          <span className={`text-xs px-1.5 py-0.5 rounded font-medium ${BADGE_CLS[fileTypeBadgeTone(file.file_type)]}`}>
                            {file.file_type.toUpperCase()}
                          </span>
                        </div>

                        {/* Per-file print progress (#1897) */}
                        {printable && (
                          <FileProgressBadge counts={progressByFileId.get(file.id) ?? NO_COUNTS} target={targetSets} t={t} />
                        )}

                        {/* Print actions for sliced files */}
                        {printable && (
                          <div className="flex items-center gap-1 shrink-0">
                            <button
                              onClick={() => onPrint(file)}
                              title={t('common.print')}
                              className="flex min-h-[44px] min-w-[44px] items-center justify-center p-1.5 rounded hover:bg-bambu-green/20 text-bambu-green transition-colors md:min-h-0 md:min-w-0"
                            >
                              <Printer className="w-4 h-4" />
                            </button>
                          </div>
                        )}
                      </div>
                    );
                  })}
                </div>
              )}
            </div>
          );
        })}
      </div>
    </ProjectPanel>
  );
}
