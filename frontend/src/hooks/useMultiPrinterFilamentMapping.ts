import { useMemo } from 'react';
import { useQueries } from '@tanstack/react-query';
import { api } from '../api/client';
import type { ExternalSlotSettings, FilamentPolicy, PrinterStatus, Printer } from '../api/client';
import { externalSlotsQueryKey } from '../utils/externalSlot';
import {
  buildAmsMapping,
  buildFilamentComparison,
  buildLoadedFilaments,
  computeAmsMapping,
  type LoadedFilament,
  type FilamentRequirement,
} from './useFilamentMapping';
import { effectivePreferLowest } from '../utils/amsHelpers';

/**
 * Match status for a single printer's filament configuration.
 */
export type PrinterMatchStatus = 'full' | 'partial' | 'missing';

/**
 * Per-printer configuration for AMS mapping.
 */
export interface PerPrinterConfig {
  /** Whether this printer uses the default mapping or has custom config */
  useDefault: boolean;
  /** Manual slot overrides for this printer (slot_id -> globalTrayId) */
  manualMappings: Record<number, number>;
  /** Whether this mapping was auto-configured */
  autoConfigured: boolean;
  /**
   * Slots whose tray the user picked in this printer's editor (#3711).
   * `manualMappings` also holds the trays auto-configure filled in, which a
   * forced colour must not be traded for.
   */
  pickedSlots?: number[];
}

/**
 * Result of filament mapping for a single printer.
 */
export interface PrinterMappingResult {
  printerId: number;
  printerName: string;
  /** Printer status data */
  status: PrinterStatus | undefined;
  /** Whether status is still loading */
  isLoading: boolean;
  /** List of loaded filaments in this printer */
  loadedFilaments: LoadedFilament[];
  /** The printer's user-given external input names (#3874), for slot labels */
  externalSlots?: ExternalSlotSettings;
  /** Auto-computed AMS mapping for this printer */
  autoMapping: number[] | undefined;
  /** Final AMS mapping (considering manual overrides) */
  finalMapping: number[] | undefined;
  /** Match status: full (all exact), partial (some mismatches), missing (type not found) */
  matchStatus: PrinterMatchStatus;
  /** Number of slots with exact match (type + color) */
  exactMatches: number;
  /** Number of slots with type-only match */
  typeOnlyMatches: number;
  /** Number of slots with missing type */
  missingTypes: number;
  /** Total required slots */
  totalSlots: number;
  /** Per-printer config */
  config: PerPrinterConfig;
  /** Per-globalTrayId inventory grams remaining, for the lowest-remain sort (#1766) */
  inventoryByTrayId?: Map<number, number>;
}

/**
 * Result of the useMultiPrinterFilamentMapping hook.
 */
export interface UseMultiPrinterFilamentMappingResult {
  /** Results for each selected printer */
  printerResults: PrinterMappingResult[];
  /** Whether any printer data is still loading */
  isLoading: boolean;
  /** Per-printer configurations */
  perPrinterConfigs: Record<number, PerPrinterConfig>;
  /** Update config for a specific printer */
  updatePrinterConfig: (printerId: number, config: Partial<PerPrinterConfig>) => void;
  /** Auto-configure all printers based on their loaded filaments */
  autoConfigureAll: () => void;
  /** Auto-configure a specific printer */
  autoConfigurePrinter: (printerId: number) => void;
  /** Get final mapping for a specific printer (for submission) */
  getFinalMapping: (printerId: number) => number[] | undefined;
  /** Check if all printers have acceptable mappings */
  allPrintersReady: boolean;
}

/**
 * Compute match details for a printer given filament requirements and loaded filaments.
 *
 * Counted off `buildFilamentComparison`, the same comparison the mapping is
 * built from, so the badge cannot disagree with the trays actually assigned.
 */
function computeMatchDetails(
  filamentReqs: FilamentRequirement[] | undefined,
  loadedFilaments: LoadedFilament[],
  manualMappings: Record<number, number>,
  preferLowest?: boolean,
  inventoryByTrayId?: Map<number, number>,
  ftsActive = false,
): { exactMatches: number; typeOnlyMatches: number; missingTypes: number; totalSlots: number; status: PrinterMatchStatus } {
  const comparison = buildFilamentComparison(
    filamentReqs && { filaments: filamentReqs },
    loadedFilaments,
    manualMappings,
    preferLowest,
    inventoryByTrayId,
    ftsActive,
  );
  const count = (status: string) => comparison.filter((f) => f.status === status).length;
  const exactMatches = count('match');
  const typeOnlyMatches = count('type_only');
  const missingTypes = count('mismatch');

  let status: PrinterMatchStatus = 'full';
  if (missingTypes > 0) {
    status = 'missing';
  } else if (typeOnlyMatches > 0) {
    status = 'partial';
  }

  return { exactMatches, typeOnlyMatches, missingTypes, totalSlots: comparison.length, status };
}

/**
 * Compute AMS mapping with manual overrides applied.
 */
function computeMappingWithOverrides(
  filamentReqs: { filaments: FilamentRequirement[] } | undefined,
  printerStatus: PrinterStatus | undefined,
  manualMappings: Record<number, number>,
  preferLowest?: boolean,
  inventoryByTrayId?: Map<number, number>,
  policies?: FilamentPolicy[] | null,
): number[] | undefined {
  const loadedFilaments = buildLoadedFilaments(printerStatus, undefined, policies);
  if (loadedFilaments.length === 0) return undefined;

  const mapping = buildAmsMapping(
    buildFilamentComparison(
      filamentReqs,
      loadedFilaments,
      manualMappings,
      preferLowest,
      inventoryByTrayId,
      printerStatus?.fila_switch?.installed === true,
    ),
  );
  // A manual pick is submitted as picked even when its tray has since dropped
  // out of the printer's status; the comparison can only describe loaded trays.
  mapping?.forEach((_, index) => {
    const manualTrayId = manualMappings[index + 1];
    if (manualTrayId !== undefined) mapping[index] = manualTrayId;
  });
  return mapping;
}

/**
 * Default per-printer config (use default mapping).
 */
const DEFAULT_PRINTER_CONFIG: PerPrinterConfig = {
  useDefault: true,
  manualMappings: {},
  autoConfigured: false,
};

/**
 * Hook to manage filament mapping for multiple printers.
 * Fetches printer status for all selected printers and computes per-printer mappings.
 */
export function useMultiPrinterFilamentMapping(
  selectedPrinterIds: number[],
  printers: Printer[] | undefined,
  filamentReqs: { filaments: FilamentRequirement[] } | undefined,
  defaultMappings: Record<number, number>,
  perPrinterConfigs: Record<number, PerPrinterConfig>,
  setPerPrinterConfigs: React.Dispatch<React.SetStateAction<Record<number, PerPrinterConfig>>>,
  preferLowest?: boolean,
  inventoryByTrayIdPerPrinter?: Map<number, Map<number, number>>,
  /**
   * The printer `defaultMappings` were resolved against — the single selected
   * printer whose shared mapping panel produced them. Tray IDs are
   * printer-relative, so they are applied only to that printer (#2799).
   * `null`/`undefined` means no manual editing has happened, and the record is
   * then empty anyway.
   */
  defaultMappingsPrinterId?: number | null,
  /** The signed-in user's filament rules (#3522), from `useFilamentPolicies` */
  policies?: FilamentPolicy[] | null,
): UseMultiPrinterFilamentMappingResult {
  // Fetch printer status for all selected printers in parallel
  const statusQueries = useQueries({
    queries: selectedPrinterIds.map((printerId) => ({
      queryKey: ['printerStatus', printerId],
      queryFn: () => api.getPrinterStatus(printerId),
      enabled: selectedPrinterIds.length > 0,
      staleTime: 5000, // Consider data fresh for 5 seconds
    })),
  });
  // The printers' external input names (#3874): display only, for the slot labels.
  const externalSlotQueries = useQueries({
    queries: selectedPrinterIds.map((printerId) => ({
      queryKey: externalSlotsQueryKey(printerId),
      queryFn: () => api.getExternalSlots(printerId),
      staleTime: 60_000,
    })),
  });

  // Build results for each printer
  const printerResults = useMemo((): PrinterMappingResult[] => {
    return selectedPrinterIds.map((printerId, index) => {
      const query = statusQueries[index];
      const printerStatus = query?.data;
      const printer = printers?.find((p) => p.id === printerId);
      const printerName = printer?.name || `Printer ${printerId}`;

      const externalSlots = externalSlotQueries[index]?.data;
      const loadedFilaments = buildLoadedFilaments(printerStatus, undefined, policies, externalSlots);
      const config = perPrinterConfigs[printerId] || DEFAULT_PRINTER_CONFIG;
      const inventoryByTrayId = inventoryByTrayIdPerPrinter?.get(printerId);
      // Per-printer gate (#1766): two printers in the same dispatch can have
      // different AMS Backup states; the sort must be skipped on the OFF ones
      // and kept on the ON ones. Computing inside the loop captures both.
      const printerPreferLowest = effectivePreferLowest(preferLowest, printerStatus?.ams_filament_backup);

      // Compute auto mapping for this printer
      const autoMapping = computeAmsMapping(filamentReqs, printerStatus, printerPreferLowest, inventoryByTrayId, policies);

      // Which manual overrides apply to THIS printer.
      //
      // A mapping entry is a global tray ID, and those only mean something on
      // the printer they were resolved against. The shared panel is only shown
      // for a single selected printer, so `defaultMappings` belongs to that one
      // printer and must not leak onto the others once the selection grows —
      // doing so is the bug in #2799. It is still applied to its own printer,
      // where the user's edits were correct and dropping them would be a silent
      // regression.
      //
      // Everything downstream — `finalMapping`, the match badge and
      // `allPrintersReady` — is derived from this one value, so what the panel
      // reports and what is submitted cannot drift apart.
      // An explicit match, never a default. `null` means we do not know which
      // printer the shared mappings were resolved against — which happens when
      // editing a model-based queue item, whose `printer_id` is null while its
      // stored `ams_mapping` seeds them. Treating "unknown" as "yours" would
      // hand those tray IDs to every selected printer, which is the bug this
      // whole change is about.
      const ownsDefaultMappings =
        defaultMappingsPrinterId != null && printerId === defaultMappingsPrinterId;
      const effectiveMappings = !config.useDefault
        ? config.manualMappings
        : ownsDefaultMappings
          ? defaultMappings
          : {};

      // Compute final mapping with overrides
      const finalMapping = computeMappingWithOverrides(
        filamentReqs, printerStatus, effectiveMappings, printerPreferLowest, inventoryByTrayId, policies,
      );

      // Compute match details
      const matchDetails = computeMatchDetails(
        filamentReqs?.filaments,
        loadedFilaments,
        effectiveMappings,
        printerPreferLowest,
        inventoryByTrayId,
        printerStatus?.fila_switch?.installed === true,
      );

      return {
        printerId,
        printerName,
        status: printerStatus,
        isLoading: query?.isLoading ?? false,
        loadedFilaments,
        externalSlots,
        autoMapping,
        finalMapping,
        matchStatus: matchDetails.status,
        exactMatches: matchDetails.exactMatches,
        typeOnlyMatches: matchDetails.typeOnlyMatches,
        missingTypes: matchDetails.missingTypes,
        totalSlots: matchDetails.totalSlots,
        config,
        inventoryByTrayId,
      };
    });
  }, [selectedPrinterIds, statusQueries, externalSlotQueries, printers, filamentReqs, perPrinterConfigs, defaultMappings, preferLowest, inventoryByTrayIdPerPrinter, defaultMappingsPrinterId, policies]);

  const isLoading = statusQueries.some((q) => q.isLoading);

  // Update config for a specific printer
  const updatePrinterConfig = (printerId: number, updates: Partial<PerPrinterConfig>) => {
    setPerPrinterConfigs((prev) => ({
      ...prev,
      [printerId]: {
        ...(prev[printerId] || DEFAULT_PRINTER_CONFIG),
        ...updates,
      },
    }));
  };

  // Auto-configure a specific printer based on its loaded filaments
  const autoConfigurePrinter = (printerId: number) => {
    const result = printerResults.find((r) => r.printerId === printerId);
    if (!result || !result.status || !filamentReqs?.filaments) return;

    // Compute optimal mapping for this printer
    const autoMapping = computeAmsMapping(
      filamentReqs,
      result.status,
      effectivePreferLowest(preferLowest, result.status?.ams_filament_backup),
      inventoryByTrayIdPerPrinter?.get(printerId),
      policies,
    );
    if (!autoMapping) return;

    // Convert autoMapping array to manualMappings record
    const manualMappings: Record<number, number> = {};
    autoMapping.forEach((globalTrayId, index) => {
      if (globalTrayId !== -1) {
        manualMappings[index + 1] = globalTrayId;
      }
    });

    updatePrinterConfig(printerId, {
      useDefault: false,
      manualMappings,
      autoConfigured: true,
      pickedSlots: [],
    });
  };

  // Auto-configure all printers
  const autoConfigureAll = () => {
    for (const printerId of selectedPrinterIds) {
      autoConfigurePrinter(printerId);
    }
  };

  // Get final mapping for a specific printer (for submission)
  const getFinalMapping = (printerId: number): number[] | undefined => {
    const result = printerResults.find((r) => r.printerId === printerId);
    return result?.finalMapping;
  };

  // Check if all printers have acceptable mappings (no missing types)
  const allPrintersReady = printerResults.every((r) => r.matchStatus !== 'missing');

  return {
    printerResults,
    isLoading,
    perPrinterConfigs,
    updatePrinterConfig,
    autoConfigureAll,
    autoConfigurePrinter,
    getFinalMapping,
    allPrintersReady,
  };
}
