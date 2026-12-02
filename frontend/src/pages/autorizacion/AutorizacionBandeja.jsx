import { useEffect, useState, useMemo, useRef } from 'react';
import { useLocation, useNavigate } from 'react-router-dom';
import { RefreshCw } from 'lucide-react';

import Drawer from '../../components/shared/Drawer';
import Pagination from '../../components/shared/Pagination';
import { VISIBILIDAD } from '../../components/shared/roles';
import { combinarHistorialObservaciones, historialDesdeEventos, historialParaGasto, mensajeErrorHistorial, observacionInicialDesdeGasto, puedeAgregarObservacion } from '../../lib/observationHistory';

import {
    addExpenseObservation,
    apiErrorMessage,
    authorizeExpense,
    currentToken,
    executeRequestAction,
    getFrontendBandeja,
    getRequestObservationEvents,
    rejectAuthorizationExpense,
} from '../../lib/api';


const HISTORIAL_MOCK = [
    {
        id: 1,
        gastoId: 1,
        autor: 'Tienda Toluca',
        rol: 'tienda',
        texto: 'Compra de insumos de papelería urgentes.',
        fecha: '10/08/2026 - 09:00 AM',
        visibilidad: VISIBILIDAD.PUBLIC
    },
    {
        id: 2,
        gastoId: 2,
        autor: 'Contabilidad',
        rol: 'contabilidad',
        texto: 'Nota interna: Se detectó duplicidad de folio fiscal, procedemos a descartar.',
        fecha: '11/08/2026 - 10:15 AM',
        visibilidad: VISIBILIDAD.INTERNO
    }
];

function formatearMonto(monto) {
    const valor = Number(monto) || 0;
    return new Intl.NumberFormat('es-MX', {
        style: 'currency',
        currency: 'MXN',
    }).format(valor);
}

function AutorizacionBandeja( { currentRole } ) {
    //const navigate = useNavigate();
    const navigate = useNavigate();
    const location = useLocation();
    
    // 1. ESTADO PARA EL FILTRO DE TIENDA
    const [filtroTienda, setFiltroTienda] = useState('todas');
    const [filtroSolicitud, setFiltroSolicitud] = useState('todas');
    const [pagina, setPagina] = useState(1);
    const [errorCarga, setErrorCarga] = useState('');
    const guardandoDecisionRef = useRef(false);

    const solicitudInicialBackendId = location.state?.solicitudBackendId || null;
    const [gastos, setGastos] = useState(() => gastosDesdeState(location.state));


    // 1. ESTADOS PARA CONTROLAR LOS PANELES Y OBSERVACIONES
    const [documentoActivo, setDocumentoActivo] = useState(null); // 'factura' | 'vale' | null
    const [observacionesAbiertas, setObservacionesAbiertas] = useState(false);
    const [gastoSeleccionado, setGastoSeleccionado] = useState(null);
    const solicitudBackendId = gastoSeleccionado?.solicitudBackendId || solicitudInicialBackendId;

    // Estado del chat de observaciones
    const [comentario, setComentario] = useState('');
    const [guardandoObservacion, setGuardandoObservacion] = useState(false);
    const guardandoObservacionRef = useRef(false);
    const [errorHistorial, setErrorHistorial] = useState('');
    const [historial, setHistorial] = useState(() => (solicitudInicialBackendId ? [] : HISTORIAL_MOCK));
    const [confirmacionAutorizacion, setConfirmacionAutorizacion] = useState(null);
    const [justificacionRechazo, setJustificacionRechazo] = useState('');
    const [errorJustificacion, setErrorJustificacion] = useState('');
    const [guardandoDecision, setGuardandoDecision] = useState(false);

    // 2. NORMALIZAR EL ROL
    const rol = String(
        currentRole || localStorage.getItem('smolboxFrontendRole') || localStorage.getItem('currentRole') || 'admin'
    ).toLowerCase().trim();

    const gastosDesglosados = gastos;

    const cargarGastosAutorizacion = async () => {
        const solicitudes = await getFrontendBandeja();
        const visibles = solicitudInicialBackendId
            ? solicitudes.filter((item) => idsIguales(item.backendId || item.backend_id, solicitudInicialBackendId))
            : solicitudes;
        const nuevosGastos = visibles.flatMap(gastosAutorizacionDesdeSolicitud);
        setGastos(nuevosGastos);
        setErrorCarga('');
        setGastoSeleccionado((actual) => {
            if (!actual) return actual;
            return nuevosGastos.find((gasto) => idsIguales(gastoHistorialId(gasto), gastoHistorialId(actual))) || null;
        });
    };



    // 2. LÓGICA PARA OBTENER TIENDAS Y FILTRAR GASTOS
    const obtenerTienda = (gasto) => gasto.tienda || 'T-001';
    const obtenerSolicitud = (gasto) => gasto.solicitudFolio || gasto.solicitudNombre || gasto.solicitudBackendId || 'Sin Solicitud';

    const tiendasDisponibles = Array.from(
        new Set(gastos.map((gasto) => obtenerTienda(gasto)))
    ).sort();

    const solicitudesDisponibles = useMemo(() => {
        const gastosFiltradosPorTienda = filtroTienda === 'todas'
            ? gastos
            : gastos.filter((gasto) => obtenerTienda(gasto) === filtroTienda);

        return Array.from(
            new Set(gastosFiltradosPorTienda.map((gasto) => obtenerSolicitud(gasto)))
        ).sort();
    }, [gastos, filtroTienda]);

    const filtroSolicitudVigente = solicitudesDisponibles.includes(filtroSolicitud) ? filtroSolicitud : 'todas';


    //const gastosFiltrados = filtroTienda === 'todas'
    //    ? gastos
    //    : gastos.filter((gasto) => obtenerTienda(gasto) === filtroTienda);
    const gastosFiltrados = useMemo(() => {
        return gastos.filter((gasto) => {
            const coincideTienda = filtroTienda === 'todas' || obtenerTienda(gasto) === filtroTienda;
            const coincideSolicitud = filtroSolicitudVigente === 'todas' || obtenerSolicitud(gasto) === filtroSolicitudVigente;
            return coincideTienda && coincideSolicitud;
        });
    }, [gastos, filtroTienda, filtroSolicitudVigente]);
    const paginaActual = Math.min(pagina, Math.max(1, Math.ceil(gastosFiltrados.length / 50)));
    const gastosPagina = gastosFiltrados.slice((paginaActual - 1) * 50, paginaActual * 50);




    useEffect(() => {
        let activo = true;

        if (!currentToken()) {
            navigate('/login');
            return () => {
                activo = false;
            };
        }

        const cargar = async () => {
            try {
                const solicitudes = await getFrontendBandeja();
                const visibles = solicitudInicialBackendId
                    ? solicitudes.filter((item) => idsIguales(item.backendId || item.backend_id, solicitudInicialBackendId))
                    : solicitudes;
                if (!activo) return;
                setGastos(visibles.flatMap(gastosAutorizacionDesdeSolicitud));
            } catch (error) {
                if (activo) alert(apiErrorMessage(error));
            }
        };

        cargar();

        return () => {
            activo = false;
        };
    }, [navigate, solicitudInicialBackendId, rol]);


    // Función para cambiar el estatus al dar clic en los botones
    const handleCambiarEstado = async (gasto, nuevoEstado, decision) => {
        const expenseId = gasto.backendId || gasto.id;
        const requestId = gasto.solicitudBackendId;
        const motivoBloqueo = motivoBloqueoDecisionAutorizacion(gasto);

        if (motivoBloqueo) {
            alert(motivoBloqueo);
            return false;
        }

        if (!requestId || !expenseId) {
            setGastos(prevGastos =>
                prevGastos.map(item =>
                    item.id === gasto.id ? { ...item, estado: nuevoEstado } : item
                )
            );
            return true;
        }

        try {
            if (nuevoEstado === 'Autorizada') {
                await authorizeExpense(expenseId, decision.note);
            } else {
                await rejectAuthorizationExpense(expenseId, decision.reason);
            }

        } catch (error) {
            alert(apiErrorMessage(error));
            return false;
        }
        setGastos((actuales) => actuales.map((item) => (
            idsIguales(gastoHistorialId(item), expenseId) ? { ...item, estado: nuevoEstado } : item
        )));
        setDocumentoActivo(null);
        setObservacionesAbiertas(false);
        setGastoSeleccionado(null);
        try {
            await cargarGastosAutorizacion();
        } catch {
            setErrorCarga('La decisi\u00f3n se guard\u00f3. No se pudo actualizar la bandeja.');
        }
        return true;
    };

    const completarAutorizacion = async (gasto) => {
        if (guardandoDecisionRef.current) return;
        guardandoDecisionRef.current = true;
        setGuardandoDecision(true);
        try {
            await executeRequestAction(gasto.solicitudBackendId, 'approve_authorization');
            setGastos((actuales) => actuales.filter((item) => item.solicitudBackendId !== gasto.solicitudBackendId));
            setDocumentoActivo(null);
            setObservacionesAbiertas(false);
            setGastoSeleccionado(null);
            try { await cargarGastosAutorizacion(); }
            catch { setErrorCarga('La autorizaci\u00f3n se complet\u00f3. No se pudo actualizar la bandeja.'); }
        } catch (error) {
            alert(apiErrorMessage(error));
        } finally {
            guardandoDecisionRef.current = false;
            setGuardandoDecision(false);
        }
    };

    const abrirConfirmacionCambio = (gasto, nuevoEstado) => {
        const motivoBloqueo = motivoBloqueoDecisionAutorizacion(gasto);

        if (motivoBloqueo) {
            alert(motivoBloqueo);
            return;
        }

        setGastoSeleccionado(gasto);
        setConfirmacionAutorizacion({ gasto, nuevoEstado });
        setJustificacionRechazo('');
        setErrorJustificacion('');
    };

    const cerrarConfirmacionCambio = () => {
        if (guardandoDecision) return;
        setConfirmacionAutorizacion(null);
        setJustificacionRechazo('');
        setErrorJustificacion('');
    };

    const confirmarDecisionAutorizacion = async () => {
        if (!confirmacionAutorizacion || guardandoDecisionRef.current) return;

        const { gasto, nuevoEstado } = confirmacionAutorizacion;
        const decision = decisionDesdeConfirmacion(nuevoEstado, justificacionRechazo);

        if (!decision) {
            setErrorJustificacion('La justificación es obligatoria para no autorizar el gasto.');
            return;
        }

        guardandoDecisionRef.current = true;
        setGuardandoDecision(true);
        const actualizado = await handleCambiarEstado(gasto, nuevoEstado, decision);
        guardandoDecisionRef.current = false;
        setGuardandoDecision(false);

        if (actualizado) {
            setConfirmacionAutorizacion(null);
            setJustificacionRechazo('');
            setErrorJustificacion('');
        }
    };

    // Helper para pintar el pill/tag de estado según su valor
    const renderEstadoBadge = (estado) => {
        switch (estado) {
            case 'Autorizada':
                return <span style={{ ...styles.badge, ...styles.badgeAutorizada }}>Autorizada</span>;
            case 'No Autorizada':
                return <span style={{ ...styles.badge, ...styles.badgeNoAutorizada }}>No Autorizada</span>;
            case 'Pendiente':
            default:
                return <span style={{ ...styles.badge, ...styles.badgePendiente }}>Pendiente</span>;
        }
    };


    useEffect(() => {
            let activo = true;
    
            // 1. Extraemos las notas iniciales ingresadas por la tienda en cada gasto
                    const obsIniciales = (gastosDesglosados || [])
                        .map(observacionInicialDesdeGasto)
                        .filter(Boolean);
    
    
            if (!solicitudBackendId) return undefined;
    
    
            getRequestObservationEvents(solicitudBackendId)
                .then((eventos) => {
    
                    if (activo) {
                        // 1. Mapeamos las observaciones que vienen del backend o eventos
                        const obsEventos = historialDesdeEventos(eventos || []);
    
                        // 3. Unificamos descartando posibles duplicados y ordenamos por fecha
                        const historialCompleto = combinarHistorialObservaciones(
                            obsIniciales,
                            obsEventos
                        );
    
                        setHistorial(historialCompleto);
                        setErrorHistorial('');
                        //setHistorial(historialDesdeEventos(eventos));
                    }
                })
                .catch((error) => {
                    if (activo) {
                        setHistorial((actual) => combinarHistorialObservaciones(obsIniciales, actual));
                        setErrorHistorial('No se pudieron actualizar las observaciones. Se conserva el historial cargado.');
                    }
                    console.error('No se pudieron cargar las observaciones', error);
                });
    
            return () => {
                activo = false;
            };
        }, [solicitudBackendId, gastosDesglosados]);


    const refrescarHistorialBackend = async (observacionGuardada = false) => {
        if (!solicitudBackendId) return;
        try {
            const eventos = await getRequestObservationEvents(solicitudBackendId);
            const obsIniciales = (gastosDesglosados || []).map(observacionInicialDesdeGasto).filter(Boolean);
            setHistorial(combinarHistorialObservaciones(obsIniciales, historialDesdeEventos(eventos)));
            setErrorHistorial('');
        } catch {
            setErrorHistorial(mensajeErrorHistorial(observacionGuardada));
        }
    };


    // HANDLERS PARA ABRIR Y CERRAR PANELES
        const handleVerDocumento = (gasto) => {
            setGastoSeleccionado(gasto);
            setDocumentoActivo('documento');
        };
    
        const handleToggleObservaciones = (gasto) => {
            setGastoSeleccionado(gasto);
            setObservacionesAbiertas(!observacionesAbiertas);
        };
    
        const handleEnviarObservacion = async (e) => {
            e.preventDefault();
            const textoObservacion = comentario.trim();
            if (!textoObservacion || guardandoObservacionRef.current || !puedeAgregarObservacion(gastoSeleccionado, { localDraft: !solicitudBackendId })) return;
    
            // REGLA 2: Asignación automática de visibilidad según el rol
            let visibilidadAsignada = VISIBILIDAD.INTERNO;
            if (['tienda', 'supervisor'].includes(rol)) {
                visibilidadAsignada = VISIBILIDAD.PUBLIC;
            }
    
            const expenseId = gastoSeleccionado.backendId || gastoSeleccionado.id;
            if (solicitudBackendId && (!expenseId || typeof expenseId !== 'string')) {
                alert('Este gasto no tiene ID de backend para guardar la observación.');
                return;
            }
    
            const nueva = {
                id: `local-${gastoHistorialId(gastoSeleccionado) || 'gasto'}-${historial.length + 1}`,
                gastoId: gastoHistorialId(gastoSeleccionado),
                autor: rol.toUpperCase(),
                rol,
                texto: textoObservacion,
                fecha: new Date().toLocaleString(),
                visibilidad: visibilidadAsignada
            };
    
            guardandoObservacionRef.current = true;
            setGuardandoObservacion(true);
            setErrorHistorial('');
            try {
                if (solicitudBackendId) {
                    await addExpenseObservation(expenseId, textoObservacion);
                    await refrescarHistorialBackend(true);
                } else {
                    setHistorial([...historial, nueva]);
                }
                setComentario('');
            } catch (error) {
                alert(apiErrorMessage(error));
            } finally {
                guardandoObservacionRef.current = false;
                setGuardandoObservacion(false);
            }
        };


    // Evaluamos si ambos están abiertos para ocultar FOLIO FISCAL
    const ocultarTienda = documentoActivo && observacionesAbiertas;


    return (
        
        <div style={styles.mainLayout}>
            <div style={styles.container}>

                {/* FILTRO DE TIENDA 
                <div style={styles.filtersRow}>
                    <label style={styles.filterLabel}>
                        Tienda
                        <select
                            value={filtroTienda}
                            onChange={(event) => setFiltroTienda(event.target.value)}
                            style={styles.filterSelect}
                        >
                            <option value="todas">Todas</option>
                            {tiendasDisponibles.map((tienda) => (
                                <option key={tienda} value={tienda}>
                                    {tienda}
                                </option>
                            ))}
                        </select>
                    </label>
                </div>*/}

                <div style={styles.filtersRow}>
                    <label style={styles.filterLabel}>
                        Tienda
                        <select
                            value={filtroTienda}
                            onChange={(event) => {
                                setPagina(1);
                                setFiltroTienda(event.target.value);
                                setFiltroSolicitud('todas'); // Reset al cambiar la tienda
                            }}
                            style={styles.filterSelect}
                        >
                            <option value="todas">Todas</option>
                            {tiendasDisponibles.map((tienda) => (
                                <option key={tienda} value={tienda}>
                                    {tienda}
                                </option>
                            ))}
                        </select>
                    </label>

                    <label style={styles.filterLabel}>
                        Solicitud
                        <select
                            value={filtroSolicitudVigente}
                            onChange={(event) => { setPagina(1); setFiltroSolicitud(event.target.value); }}
                            style={styles.filterSelect}
                        >
                            <option value="todas">Todas</option>
                            {solicitudesDisponibles.map((solicitud) => (
                                <option key={solicitud} value={solicitud}>
                                    {solicitud}
                                </option>
                            ))}
                        </select>
                    </label>
                </div>

                {errorCarga && (
                    <div role="alert" style={{ display: 'flex', alignItems: 'center', gap: 8, padding: '8px 0', flexWrap: 'wrap' }}>
                        <span>{errorCarga}</span>
                        <button type="button" title="Actualizar bandeja" aria-label="Actualizar bandeja" style={styles.iconBtn} onClick={() => cargarGastosAutorizacion().catch(() => setErrorCarga('No se pudo actualizar la bandeja.'))}>
                            <RefreshCw size={18} />
                        </button>
                    </div>
                )}


                {/* ENCABEZADOS DE LA TABLA */}
                <div style={{ overflowX: 'auto', maxWidth: '100%' }} data-authorization-table>
                <div style={{ minWidth: gastosFiltrados.length ? 1000 : undefined }}>
                <div style={{ ...styles.tableHeader, display: gastosFiltrados.length ? 'flex' : 'none' }}>
                    <span style={{ flex: 1.5 }}></span>

                    {/* OCULTAR ENCABEZADO DE TIENDA SI AMBOS PANELES ESTÁN ABIERTOS */}
                    {!ocultarTienda && (
                        <span style={{ flex: 1, textAlign: 'center', fontWeight: 'bold' }}>TIENDA</span>
                    )}

                    <span style={{ flex: 1.5, textAlign: 'center', fontWeight: 'bold' }}>TIPO DE GASTO</span>
                    <span style={{ flex: 1.2, textAlign: 'center', fontWeight: 'bold' }}>MONTO</span>
                    <span style={{ flex: 1.5, textAlign: 'center', fontWeight: 'bold' }}>SOLICITUD</span>
                    <span style={{ flex: 1.5, textAlign: 'center', fontWeight: 'bold' }}>¿AUTORIZADO?</span>
                    <span style={{ flex: 2.5, textAlign: 'center', fontWeight: 'bold' }}>HERRAMIENTAS</span>
                </div>

                {/* LISTA DE FILAS DE GASTOS */}
                <div style={styles.listContainer}>
                    {gastosFiltrados.length === 0 ? (
                        <div style={styles.emptyState}>
                            No hay gastos que coincidan con los filtros seleccionados.
                        </div>
                    ) : (
                    gastosPagina.map((gasto, index) => {
                        const motivoBloqueo = motivoBloqueoDecisionAutorizacion(gasto);
                        const montoGasto = gasto.monto ?? gasto.totalAmount ?? gasto.amount ?? 0;

                        return (
                        <div
                            key={gasto.id}
                            style={styles.rowCard}
                            data-audit-request-id={gasto.solicitudBackendId || undefined}
                            data-audit-expense-id={gasto.backendId || undefined}
                        >
                            {/* NOMBRE DEL GASTO */}
                            <div style={{ flex: 1.5, paddingLeft: '20px', fontWeight: '500', color: '#333' }}>
                                {gasto.nombre}
                            </div>

                            {/* TIENDA */}
                            {/* OCULTAR CELDA DE FOLIO SI AMBOS PANELES ESTÁN ABIERTOS */}
                            {!ocultarTienda && (
                                <div style={{ flex: 1, textAlign: 'center', color: '#444' }}>
                                    {gasto.tienda}
                                </div>
                            )}
                            

                            {/* TIPO DE GASTO */}
                            <div style={{ flex: 1.5, textAlign: 'center', color: '#444' }}>
                                {gasto.tipo}
                            </div>


                            {/* MONTO */}
                            <div style={{ flex: 1.2, textAlign: 'center', color: '#333', fontWeight: '700' }}>
                                {formatearMonto(montoGasto)}
                            </div>


                            {/* SOLICITUD */}
                            <div style={{ flex: 1.5, textAlign: 'center', color: '#444' }}>
                                    {gasto.solicitudFolio || gasto.solicitudNombre || 'Sin Solicitud'}
                                </div>


                            {/* ESTATUS VISUAL */}
                            <div style={{ flex: 1.5, display: 'flex', justifyContent: 'center' }}>
                                {renderEstadoBadge(gasto.estado)}
                            </div>

                            {/* ACCIONES / BOTONES DE CAMBIO DE ESTATUS Y HERRAMIENTAS */}
                            <div style={styles.actionsContainer}>
                                {gasto.puedeCompletarAutorizacion && index === gastosPagina.findIndex((item) => item.solicitudBackendId === gasto.solicitudBackendId) && (
                                    <button type="button" disabled={guardandoDecision} style={styles.btnAutorizar} onClick={() => completarAutorizacion(gasto)}>
                                        {'Completar autorizaci\u00f3n'}
                                    </button>
                                )}
                                {gasto.estado === 'Pendiente' && !motivoBloqueo ? (
                                    <>
                                        <button
                                            style={styles.btnAutorizar}
                                            onClick={() => abrirConfirmacionCambio(gasto, 'Autorizada')}
                                        >
                                            {ocultarTienda ? '✓' : 'AUTORIZAR'}
                                        </button>
                                        <button
                                            style={styles.btnNoAutorizar}
                                            onClick={() => abrirConfirmacionCambio(gasto, 'No Autorizada')}
                                        >
                                            {ocultarTienda ? '✕' : 'NO AUTORIZAR'}
                                        </button>
                                    </>
                                ) : gasto.estado === 'Pendiente' && motivoBloqueo ? (
                                        <span style={styles.actionBlockedText} title={motivoBloqueo}>
                                            {ocultarTienda ? 'Sin acciones' : 'No disponible'}
                                        </span>
                                ) : gasto.puedeCompletarAutorizacion ? null : (
                                        <div style={{ minWidth: ocultarTienda ? '70px' : '220px' }}></div>
                                    )}

                                <button style={styles.iconBtn} title="Ver Documento" onClick={() => handleVerDocumento(gasto)}>
                                    <img src="/Factura.png" alt="Documento" style={styles.iconImg} />
                                </button>

                                <button style={styles.iconBtn} title="Observaciones" onClick={() => handleToggleObservaciones(gasto)}>
                                    <img src="/Observacion.png" alt="Observaciones" style={styles.iconImg} />
                                </button>
                            </div>
                            
                        </div>
                        );
                        })
                    )}
                </div>
                </div>
                </div>
                <Pagination page={paginaActual} total={gastosFiltrados.length} onPageChange={setPagina} />
            </div>

            {/* PANEL DERECHO (DRAWER INTEGRADOR) */}
            <Drawer 
                documentoActivo={documentoActivo}
                observacionesAbiertas={observacionesAbiertas}
                gasto={gastoSeleccionado}
                onCloseDocumento={() => setDocumentoActivo(null)}
                onCloseObservaciones={() => setObservacionesAbiertas(false)}
                comentario={comentario}
                setComentario={setComentario}

                // REGLA 2: Filtramos el historial según los permisos del ROL ACTUAL
                historial={historialParaGasto(historial, gastoSeleccionado, rol)}
                onEnviarObservacion={handleEnviarObservacion}
                currentRole={rol}
                puedeAgregarObservacion={puedeAgregarObservacion(gastoSeleccionado, { localDraft: !solicitudBackendId })}
                guardandoObservacion={guardandoObservacion}
                errorObservaciones={errorHistorial}
                onReintentarObservaciones={() => refrescarHistorialBackend()}
                auditRequestId={gastoSeleccionado?.solicitudBackendId}
                auditExpenseId={gastoSeleccionado?.backendId}
            />

            {confirmacionAutorizacion && (
                <div
                    style={styles.modalOverlay}
                    data-audit-request-id={confirmacionAutorizacion.gasto?.solicitudBackendId || undefined}
                    data-audit-expense-id={confirmacionAutorizacion.gasto?.backendId || undefined}
                >
                    <div style={styles.modal}>
                        <h3 style={styles.modalTitle}>
                            {confirmacionAutorizacion.nuevoEstado === 'Autorizada'
                                ? 'Confirmar autorización'
                                : 'No autorizar gasto'}
                        </h3>
                        <p style={styles.modalText}>
                            {confirmacionAutorizacion.nuevoEstado === 'Autorizada'
                                ? `¿Confirmas autorizar ${confirmacionAutorizacion.gasto?.nombre || 'este gasto'}?`
                                : `Escribe la justificación para no autorizar ${confirmacionAutorizacion.gasto?.nombre || 'este gasto'}.`}
                        </p>
                        {confirmacionAutorizacion.nuevoEstado === 'No Autorizada' && (
                            <>
                                <textarea
                                    style={styles.modalTextarea}
                                    value={justificacionRechazo}
                                    onChange={(event) => {
                                        setJustificacionRechazo(event.target.value);
                                        if (errorJustificacion) setErrorJustificacion('');
                                    }}
                                    placeholder="Justificación"
                                    disabled={guardandoDecision}
                                />
                                {errorJustificacion && (
                                    <p style={styles.modalError}>{errorJustificacion}</p>
                                )}
                            </>
                        )}
                        <div style={styles.modalActions}>
                            <button
                                type="button"
                                style={styles.btnCancelarModal}
                                onClick={cerrarConfirmacionCambio}
                                disabled={guardandoDecision}
                            >
                                Cancelar
                            </button>
                            <button
                                type="button"
                                style={
                                    confirmacionAutorizacion.nuevoEstado === 'Autorizada'
                                        ? styles.btnConfirmarModal
                                        : styles.btnRechazarModal
                                }
                                onClick={confirmarDecisionAutorizacion}
                                disabled={guardandoDecision}
                            >
                                {guardandoDecision
                                    ? 'Guardando...'
                                    : confirmacionAutorizacion.nuevoEstado === 'Autorizada'
                                        ? 'AUTORIZAR'
                                        : 'NO AUTORIZAR'}
                            </button>
                        </div>
                    </div>
                </div>
            )}
        </div>
    );
}

// ESTILOS EN OBJETO CSS-IN-JS
const styles = {
    mainLayout: {
        display: 'flex',
        width: '100%',
        height: 'calc(100vh - 160px)', 
        overflow: 'hidden',
    },

    container: {
        flex: 1,
        minWidth: 0,
        maxWidth: '1330px',
        margin: '0 auto',
        padding: '20px',
        fontFamily: 'sans-serif',
        overflowY: 'auto',
    },


    filtersRow: {
        display: 'flex',
        flexWrap: 'wrap',
        justifyContent: 'flex-end',
        alignItems: 'center',
        gap: '16px',
        marginBottom: '16px',
    },
    filterLabel: {
        display: 'flex',
        alignItems: 'center',
        gap: '8px',
        fontSize: '13px',
        fontWeight: '700',
        color: '#000000',
    },
    filterSelect: {
        border: '1px solid var(--sb-btnBorder)',
        borderRadius: '8px',
        backgroundColor: '#ffffff',
        color: '#000000',
        fontSize: '13px',
        padding: '7px 10px',
        minWidth: '120px',
    },
    emptyState: {
        textAlign: 'center',
        padding: '20px',
        color: '#000000',
        fontSize: '13px',
    },


    tableHeader: {
        display: 'flex',
        alignItems: 'center',
        padding: '12px 16px',
        marginBottom: '10px',
        fontSize: '14px',
        color: '#111',
    },
    listContainer: {
        display: 'flex',
        flexDirection: 'column',
        gap: '10px',
    },
    rowCard: {
        display: 'flex',
        alignItems: 'center',
        backgroundColor: 'var(--bg)',
        border: '1px solid var(--border)', // Borde rosa idéntico a la imagen
        borderRadius: '10px',
        padding: '2px 10px',
        fontSize: '13px',
        boxShadow: '0 2px 4px var(--shadow)',
    },
    // BADGES DE ESTATUS
    badge: {
        padding: '4px 16px',
        borderRadius: '6px',
        fontSize: '13px',
        fontWeight: '500',
        display: 'inline-block',
        textAlign: 'center',
    },
    badgePendiente: {
        backgroundColor: 'var(--sb-revisionBg)',
        color: 'var(--text-revision)',
    },
    badgeAutorizada: {
        backgroundColor: 'var(--sb-pagadaBg)',
        color: 'var(--text-pagada)',
    },
    badgeNoAutorizada: {
        backgroundColor: 'var(--sb-denegadaBg)',
        color: 'var(--text-denegada)',
    },
    // ACCIONES
    actionsContainer: {
        flex: 2.5,
        display: 'flex',
        alignItems: 'center',
        justifyContent: 'flex-end',
        gap: '10px',
        paddingRight: '15px',
    },
    btnAutorizar: {
        backgroundColor: 'var(--text-pagada)', // Verde
        color: 'var(--text-CBtn)',
        border: 'none',
        borderRadius: '6px',
        padding: '6px 8px',
        fontSize: '11px',
        fontWeight: 'bold',
        cursor: 'pointer',
    },
    btnNoAutorizar: {
        backgroundColor: 'var(--text-denegada)', // Naranja
        color: 'var(--text-CBtn)',
        border: 'none',
        borderRadius: '6px',
        padding: '6px 10px',
        fontSize: '11px',
        fontWeight: 'bold',
        cursor: 'pointer',
    },
    actionBlockedText: {
        minWidth: '220px',
        color: '#7a6f6f',
        fontSize: '12px',
        fontWeight: '600',
        textAlign: 'center',
    },
    herramientasContainer: {
        display: 'flex',
        alignItems: 'center',
        gap: '6px',
        marginLeft: '8px',
    },
    iconBtn: {
        background: 'none',
        border: 'none',
        cursor: 'pointer',
        padding: '2px',
        display: 'flex',
        alignItems: 'center',
        justifyContent: 'center',
    },
    iconImg: {
        width: '18px',
        height: '18px',
        objectFit: 'contain',
    },
    modalOverlay: {
        position: 'fixed',
        inset: 0,
        backgroundColor: 'rgba(78, 68, 68, 0.35)',
        display: 'flex',
        alignItems: 'center',
        justifyContent: 'center',
        zIndex: 1000,
    },
    modal: {
        width: 'min(420px, calc(100vw - 32px))',
        backgroundColor: 'var(--bg)',
        border: '1px solid var(--border)',
        borderRadius: '10px',
        boxShadow: '0 12px 30px rgba(0, 0, 0, 0.18)',
        padding: '22px',
        fontFamily: 'sans-serif',
    },
    modalTitle: {
        margin: '0 0 10px',
        fontSize: '18px',
        color: 'var(--text)',
    },
    modalText: {
        margin: '0 0 14px',
        fontSize: '13px',
        lineHeight: 1.4,
        color: '#333',
    },
    modalTextarea: {
        width: '100%',
        minHeight: '92px',
        resize: 'vertical',
        border: '1px solid var(--border)',
        borderRadius: '6px',
        padding: '10px',
        fontSize: '14px',
        fontFamily: 'sans-serif',
        boxSizing: 'border-box',
        color: '#000000',
        background: '#ffffff'
    },
    modalError: {
        margin: '8px 0 0',
        fontSize: '12px',
        color: 'var(--text-denegada)',
    },
    modalActions: {
        display: 'flex',
        justifyContent: 'flex-end',
        gap: '10px',
        marginTop: '18px',
    },
    btnCancelarModal: {
        backgroundColor: 'transparent',
        color: '#333',
        border: '1px solid var(--border)',
        borderRadius: '6px',
        padding: '8px 14px',
        fontSize: '12px',
        fontWeight: 'bold',
        cursor: 'pointer',
    },
    btnConfirmarModal: {
        background: 'var(--gradient)',
        color: 'var(--text-CBtn)',
        border: 'none',
        borderRadius: '6px',
        padding: '8px 14px',
        fontSize: '13px',
        fontWeight: '600',
        cursor: 'pointer',
    },
    btnRechazarModal: {
        background: 'var(--gradient)',
        color: 'var(--text-CBtn)',
        border: 'none',
        borderRadius: '6px',
        padding: '8px 14px',
        fontSize: '13px',
        fontWeight: '600',
        cursor: 'pointer',
    },
};

export default AutorizacionBandeja;


function gastosDesdeState(state) {
    if (!state?.desglose?.length) return [];
    return state.desglose
        .filter((gasto) => !gastoFueEliminado(gasto))
        .map((gasto) => ({
            ...gasto,
            backendId: gasto.backendId || gasto.backend_id || gasto.id,
            solicitudBackendId: state.solicitudBackendId || gasto.solicitudBackendId,
            solicitudStatus: state.solicitudStatus || state.solicitud?.backendStatus || state.solicitud?.backend_status || '',
            tienda: gasto.tienda || state.solicitud?.tienda || '',
            tipo: gasto.tipo || gasto.type || '',
            estado: estadoAutorizacionDesdeGasto(gasto),
        }));
}

function gastosAutorizacionDesdeSolicitud(solicitud) {
    const solicitudBackendId = solicitud?.backendId || solicitud?.backend_id;
    const solicitudStatus = solicitud?.backendStatus || solicitud?.backend_status;
    if (!['submitted', 'authorization_review'].includes(solicitudStatus)) return [];

    return (solicitud?.gastos || [])
        .filter((gasto) => Boolean(gasto.requiresAuthorization || gasto.requires_authorization))
        .filter((gasto) => !gastoFueEliminado(gasto))
        .filter(gastoTieneMontoPositivo)
        .map((gasto) => ({
            ...gasto,
            backendId: gasto.backendId || gasto.backend_id || gasto.id,
            solicitudBackendId,
            solicitudStatus,
            puedeCompletarAutorizacion: solicitud?.readyForAuthorizationApproval === true
                && solicitud?.availableActions?.includes('approve_authorization'),
            solicitudFolio: solicitud?.folio || solicitud?.id,
            tienda: gasto.tienda || solicitud?.tienda || '',
            tipo: gasto.tipo || gasto.type || 'Gasto General',
            estado: estadoAutorizacionDesdeGasto(gasto),
            urlFactura: gasto.urlFactura || gasto.url_factura || null,
            urlVale: gasto.urlVale || gasto.url_vale || null,
            urlRecibo: gasto.urlRecibo || gasto.downloadUrl,
            urlGasto: gasto.urlGasto || gasto.urlRecibo || gasto.downloadUrl,
        }));
}

function estadoAutorizacionDesdeGasto(gasto) {
    const autorizacion = String(gasto?.autorizacion || '').toLowerCase().trim();
    const status = String(gasto?.backendStatus || gasto?.backend_status || gasto?.status || '').toLowerCase().trim();

    if (autorizacion === 'autorizado' || status === 'approved') return 'Autorizada';
    if (autorizacion === 'no_autorizado' || status === 'rejected') return 'No Autorizada';
    return 'Pendiente';
}

function gastoFueEliminado(gasto) {
    const status = String(gasto?.backendStatus || gasto?.backend_status || gasto?.status || gasto?.estado || '')
        .toLowerCase()
        .trim();

    return ['removed', 'deleted', 'eliminado'].includes(status);
}

function gastoTieneMontoPositivo(gasto) {
    const monto = gasto?.monto ?? gasto?.amount;
    if (monto === null || monto === undefined || monto === '') return true;

    const valor = Number(monto);
    if (Number.isNaN(valor)) return true;

    return valor > 0;
}

function motivoBloqueoDecisionAutorizacion(gasto) {
    const autorizacion = String(gasto?.autorizacion || '').toLowerCase().trim();
    const expenseStatus = String(gasto?.backendStatus || gasto?.backend_status || gasto?.status || gasto?.estado || '')
        .toLowerCase()
        .trim();
    const solicitudStatus = String(gasto?.solicitudStatus || gasto?.solicitud_status || '')
        .toLowerCase()
        .trim();

    if (
        autorizacion === 'no_autorizado'
        || ['removed', 'rejected', 'deleted', 'eliminado', 'no autorizado', 'no_autorizado'].includes(expenseStatus)
    ) {
        return 'Este gasto ya fue eliminado o rechazado y no se puede modificar.';
    }

    if (solicitudStatus && !['submitted', 'authorization_review'].includes(solicitudStatus)) {
        return 'La solicitud ya no está en revisión de autorización. Actualiza la pantalla para ver el estado actual.';
    }

    return '';
}

function decisionDesdeConfirmacion(nuevoEstado, justificacionRechazo) {
    if (nuevoEstado === 'Autorizada') {
        return { note: 'Gasto autorizado desde pantalla de autorización.' };
    }

    const cleanReason = justificacionRechazo.trim();
    if (!cleanReason) return null;

    return { reason: cleanReason };
}


function gastoHistorialId(gasto) {
    return gasto?.backendId ?? gasto?.backend_id ?? gasto?.id ?? null;
}

function idsIguales(uno, dos) {
    if (uno === null || uno === undefined || dos === null || dos === undefined) return false;
    return String(uno) === String(dos);
}
