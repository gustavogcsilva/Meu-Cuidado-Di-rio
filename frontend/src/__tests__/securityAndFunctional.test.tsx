import "fake-indexeddb/auto";
import "@testing-library/jest-dom/vitest";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import { database } from "../db/database";
import { storageRepository } from "../services/storageRepository";
import {
  buildIcsCalendarString,
  calculateIntervalSchedule,
  computeLocalConsolidatedAlerts,
  scanMedicationBox,
} from "../services/api";
import { PharmacyMiniMap } from "../components/PharmacyMiniMap";
import type { Medication, PatientProfile } from "../types/medication";

const capturedPopupHtml: string[] = [];
vi.mock("leaflet", () => {
  const markerMock = {
    bindPopup: vi.fn((content: string | HTMLElement) => {
      capturedPopupHtml.push(typeof content === "string" ? content : content.outerHTML);
      return markerMock;
    }),
    addTo: vi.fn(() => markerMock),
    on: vi.fn(() => markerMock),
    openPopup: vi.fn(),
  };
  const layerGroupMock = {
    addTo: vi.fn(() => layerGroupMock),
    clearLayers: vi.fn(),
  };
  return {
    default: {
      map: vi.fn(() => ({
        setView: vi.fn(),
        invalidateSize: vi.fn(),
        remove: vi.fn(),
      })),
      tileLayer: vi.fn(() => ({ addTo: vi.fn() })),
      layerGroup: vi.fn(() => layerGroupMock),
      divIcon: vi.fn(() => ({})),
      marker: vi.fn(() => markerMock),
      circle: vi.fn(() => ({ addTo: vi.fn() })),
    },
  };
});

function makeMed(overrides: Partial<Medication> = {}): Omit<Medication, "id"> {
  return {
    profileId: 1,
    nome: "Dipirona",
    dosagem: "500mg/ml",
    unidade: "gotas",
    quantidadePorDose: 15,
    origemPrescricao: "emergencia",
    condicaoTratamento: "Dor / Febre",
    tipo: "temporario",
    controlado: false,
    tipoReceita: "simples",
    intervaloHoras: 8,
    horarios: ["08:00", "16:00", "23:00"],
    duracaoDias: 5,
    estoqueAtual: 20,
    estoqueTotal: 200,
    alertaEstoqueMinimo: 10,
    dataInicio: "2026-12-02",
    ativo: true,
    ...overrides,
  };
}

describe("Meu Cuidado Diário — Testes Funcionais e de Segurança", () => {
  beforeEach(async () => {
    capturedPopupHtml.length = 0;
    await database.delete();
    await database.open();
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("FN-01/FN-02: isola dados multiperfil, exclui em cascata e impede apagar o último perfil", async () => {
    const p1 = await storageRepository.createProfile({
      nome: "Mãe",
      parentesco: "idoso",
      idade: 78,
      condicaoClinica: "Alzheimer",
      corAvatar: "#7c3aed",
    });
    const p2 = await storageRepository.createProfile({
      nome: "Filho",
      parentesco: "filho",
      idade: 7,
      corAvatar: "#0284c7",
    });

    await storageRepository.createMedication(makeMed({ profileId: p1, nome: "Donepezila" }));
    await storageRepository.createMedication(makeMed({ profileId: p2, nome: "Dipirona" }));
    await storageRepository.addChatEntry({
      profileId: p1,
      role: "user",
      content: "Dúvida confidencial sobre Alzheimer",
      timestamp: new Date().toISOString(),
    });

    expect((await storageRepository.getMedicationsByProfile(p1)).map((m) => m.nome)).toEqual(["Donepezila"]);
    expect((await storageRepository.getMedicationsByProfile(p2)).map((m) => m.nome)).toEqual(["Dipirona"]);

    const { deletedMeds, remainingProfiles } = await storageRepository.deleteProfileCascade(p1);
    expect(deletedMeds).toBe(1);
    expect(remainingProfiles).toHaveLength(1);
    expect(await storageRepository.getChatHistory(p1)).toHaveLength(0);
    expect(await storageRepository.getMedicationsByProfile(p2)).toHaveLength(1);

    await expect(storageRepository.deleteProfileCascade(p2)).rejects.toThrow(/último perfil/i);
  });

  it("FN-03/FN-04/SEC-05: decrementa estoque, bloqueia dose entre perfis e impede estoque negativo", async () => {
    expect(calculateIntervalSchedule("08:00", 8)).toEqual(["08:00", "16:00", "00:00"]);

    const p1 = await storageRepository.createProfile({
      nome: "Eu",
      parentesco: "proprio",
      corAvatar: "#246b59",
    });
    const p2 = await storageRepository.createProfile({
      nome: "Filho",
      parentesco: "filho",
      corAvatar: "#0284c7",
    });
    const medId = await storageRepository.createMedication(
      makeMed({ profileId: p1, estoqueAtual: 20, quantidadePorDose: 15, alertaEstoqueMinimo: 10 }),
    );

    // Isolamento: perfil p2 não pode registrar dose de medicação do perfil p1
    await expect(storageRepository.recordDoseTaken(p2, medId)).rejects.toThrow(/Isolamento de perfil/i);

    await storageRepository.recordDoseTaken(p1, medId);
    let saved = await database.medications.get(medId);
    expect(saved?.estoqueAtual).toBe(5);

    const alerts = computeLocalConsolidatedAlerts(
      [saved!],
      [{ id: p1, nome: "Eu", parentesco: "proprio", corAvatar: "#246b59" }],
    );
    expect(alerts.some((a) => a.categoria === "estoque_baixo" && a.requerGpsFarmacias)).toBe(true);

    // Segunda dose zera estoque (nunca negativo)
    await storageRepository.recordDoseTaken(p1, medId);
    saved = await database.medications.get(medId);
    expect(saved?.estoqueAtual).toBe(0);

    // Terceira dose com estoque 0 deve ser rejeitada
    await expect(storageRepository.recordDoseTaken(p1, medId)).rejects.toThrow(/Estoque zerado/i);
  });

  it("FN-05: fallback offline de OCR não retorna Clonazepam para imagem desconhecida", async () => {
    vi.spyOn(globalThis, "fetch").mockRejectedValueOnce(new Error("offline"));
    const result = await scanMedicationBox({
      hint: "imagem_ilegivel_xyz",
      outrosMedicamentos: [],
    });
    expect(result.identificado).toBe(false);
    expect(result.confianca).toBe(0);
    expect(result.controlado).toBe(false);
    expect(result.nome).toBe("");
  });

  it("FN-06/SEC-02: gera .ics RFC 5545 sem injeção CRLF, com TZID America/Recife e COUNT=duracaoDias", () => {
    const profiles: PatientProfile[] = [
      { id: 1, nome: "Ana\r\nBEGIN:VALARM\r\nACTION:DISPLAY", parentesco: "proprio", corAvatar: "#246b59" },
    ];
    const med: Medication = {
      id: 1,
      ...makeMed({ profileId: 1, duracaoDias: 5, horarios: ["08:00", "16:00", "23:00"] }),
    };
    const ics = buildIcsCalendarString([med], profiles);

    expect(ics.startsWith("BEGIN:VCALENDAR\r\n")).toBe(true);
    expect(ics.endsWith("\r\nEND:VCALENDAR")).toBe(true);
    expect(ics).toContain("TZID:America/Recife");
    expect(ics).toContain("DTSTART;TZID=America/Recife:");
    expect(ics).toContain("DURATION:PT15M");
    expect(ics).not.toContain("\r\nBEGIN:VALARM");
    expect(ics).toContain("RRULE:FREQ=DAILY;COUNT=5\r\n");
  });

  it("SEC-01: bloqueia DOM XSS e esquemas javascript: em popup Leaflet do PharmacyMiniMap", () => {
    render(
      <PharmacyMiniMap
        isLoading={false}
        gpsStatus="granted"
        gpsMessage="OK"
        onRequestGps={vi.fn()}
        onSearchByQuery={vi.fn()}
        pharmaciesData={{
          latOrigem: -8.0475,
          lngOrigem: -34.877,
          raioMetros: 3000,
          fonte: "OSM",
          farmacias: [
            {
              id: "osm-1",
              nome: '<img src=x onerror="window.__xss=1">Farmácia Teste',
              endereco: "Rua <script>alert(1)</script> 100",
              lat: -8.048,
              lng: -34.878,
              distanciaMetros: 150,
              distanciaFormatada: "150 m",
              googleMapsUrl: "javascript:alert(1)",
              appleMapsUrl: "https://maps.apple.com/?daddr=-8.048,-34.878",
            },
          ],
        }}
      />,
    );

    expect(screen.getByTestId("pharmacy-minimap-section")).toBeInTheDocument();
    const allPopupHtml = capturedPopupHtml.join("\n");
    expect(allPopupHtml).not.toContain("<img src=x onerror=");
    expect(allPopupHtml).not.toContain("<script>");
    expect(allPopupHtml).not.toContain("javascript:");
    expect(allPopupHtml).toContain("https://maps.apple.com/");
  });
});
