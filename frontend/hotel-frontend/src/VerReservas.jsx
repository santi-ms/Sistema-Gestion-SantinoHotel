import { useEffect, useState } from "react";
import axios from "axios";
import { useNavigate } from "react-router-dom";
import { API_BASE_URL, TOKEN_KEY } from "./config";
import { useToast } from "./components/ToastContainer";
import {
  obtenerFechaISOArgentina,
  obtenerHoyArgentinaISO,
  formatearSoloFecha,
  formatearFechaLarga,
  formatearSoloHora
} from "./utils/fechas";
import {
  Calendar,
  User,
  Home,
  Search,
  Filter,
  Download,
  Eye,
  Clock,
  CheckCircle,
  XCircle,
  AlertCircle,
  CalendarDays,
  MapPin,
  DollarSign,
  Trash2,
  X,
  RefreshCw,
  MessageCircle
} from "lucide-react";
import ConfirmModal from "./components/ConfirmModal";
import Modal from "./components/Modal";
import { SkeletonTable, SkeletonStats } from "./components/Skeleton";
import { EmptyState } from "./components/EmptyState";
import AppLayout from "./components/Layout/AppLayout";

const ITEMS_POR_PAGINA = 20;

export default function VerReservas() {
  const [reservas, setReservas] = useState([]);
  const [reservasFiltradas, setReservasFiltradas] = useState([]);
  const [cargando, setCargando] = useState(true);
  const [filtroTexto, setFiltroTexto] = useState("");
  const [filtroEstado, setFiltroEstado] = useState("todas");
  const [filtroFechaDesde, setFiltroFechaDesde] = useState("");
  const [filtroFechaHasta, setFiltroFechaHasta] = useState("");
  const [paginaActual, setPaginaActual] = useState(1);
  const [mostrarConfirmEliminar, setMostrarConfirmEliminar] = useState(false);
  const [reservaEliminarId, setReservaEliminarId] = useState(null);
  const [mostrarDetalles, setMostrarDetalles] = useState(false);
  const [reservaDetalle, setReservaDetalle] = useState(null);
  const [mostrarCambiarHabitacion, setMostrarCambiarHabitacion] = useState(false);
  const [reservaCambiarHabitacion, setReservaCambiarHabitacion] = useState(null);
  const [nuevaHabitacion, setNuevaHabitacion] = useState("");
  const [habitaciones, setHabitaciones] = useState([]);
  const [cargandoHabitaciones, setCargandoHabitaciones] = useState(false);
  const navigate = useNavigate();
  const { error: errorToast } = useToast();

  useEffect(() => {
    const controller = new AbortController();
    const obtener = async () => {
      setCargando(true);
      try {
        const token = localStorage.getItem(TOKEN_KEY);
        const res = await axios.get(`${API_BASE_URL}/reservas`, {
          headers: { Authorization: `Bearer ${token}` },
          signal: controller.signal
        });
        setReservas(res.data);
        setReservasFiltradas(res.data);
      } catch (error) {
        if (axios.isCancel(error)) return;
        console.error("Error al obtener reservas:", error);
        errorToast("No se pudieron cargar las reservas");
      } finally {
        setCargando(false);
      }
    };
    obtener();
    obtenerHabitaciones();
    return () => controller.abort();
  }, []);

  const obtenerHabitaciones = async () => {
    try {
      const token = localStorage.getItem(TOKEN_KEY);
      const res = await axios.get(`${API_BASE_URL}/habitaciones`, {
        headers: { Authorization: `Bearer ${token}` }
      });
      setHabitaciones(res.data);
    } catch (error) {
      console.error("Error al obtener habitaciones:", error);
      errorToast("No se pudieron cargar las habitaciones");
    }
  };

  // Función para determinar el estado de una reserva
  const obtenerEstadoReserva = (reserva) => {
    // Si está cancelada, siempre retornar cancelada
    if (reserva.estado === "cancelada") {
      return "cancelada";
    }
    
    // Comparar por día calendario argentino (strings YYYY-MM-DD, comparables
    // lexicográficamente). Usar objetos Date locales haría depender el estado
    // de la zona horaria del navegador.
    const hoy = obtenerHoyArgentinaISO();
    const checkin = obtenerFechaISOArgentina(reserva.fecha_checkin);
    const checkout = obtenerFechaISOArgentina(reserva.fecha_checkout);

    if (!checkin || !checkout) {
      return reserva.estado || "pendiente";
    }

    // Si ya pasó la fecha de checkout, debe ser completada o finalizada
    if (hoy >= checkout) {
      // Si tiene estado "completada" en BD, usar ese
      if (reserva.estado === "completada") {
        return "completada";
      }
      // Si no, retornar "finalizada" (reservas antiguas sin estado)
      return "finalizada";
    }
    
    // Si aún no ha llegado el check-in, es pendiente
    if (hoy < checkin) {
      return "pendiente";
    }
    
    // Si estamos entre check-in y check-out, es activa
    if (hoy >= checkin && hoy < checkout) {
      // Si tiene estado en BD y no es cancelada, usarlo
      if (reserva.estado && reserva.estado !== "cancelada") {
        return reserva.estado;
      }
      return "activa";
    }
    
    // Fallback
    return "pendiente";
  };

  // Función para cancelar/eliminar reserva
  const abrirConfirmEliminar = (id) => {
    setReservaEliminarId(id);
    setMostrarConfirmEliminar(true);
  };

  const abrirDetalles = (reserva) => {
    setReservaDetalle(reserva);
    setMostrarDetalles(true);
  };

  const abrirCambiarHabitacion = (reserva) => {
    setReservaCambiarHabitacion(reserva);
    setNuevaHabitacion("");
    setMostrarCambiarHabitacion(true);
  };

  const cambiarHabitacion = async () => {
    if (!nuevaHabitacion || nuevaHabitacion === reservaCambiarHabitacion.habitacion_id.toString()) {
      alert("Por favor selecciona una habitación diferente");
      return;
    }

    // Verificar que la habitación seleccionada existe
    const habitacionSeleccionada = habitaciones.find(h => h.id.toString() === nuevaHabitacion);
    if (!habitacionSeleccionada) {
      alert("Error: Habitación seleccionada no encontrada");
      return;
    }


    setCargandoHabitaciones(true);
    try {
      const token = localStorage.getItem(TOKEN_KEY);
      const habitacionIdFinal = parseInt(nuevaHabitacion);
      
      const response = await axios.put(`${API_BASE_URL}/reservas/${reservaCambiarHabitacion.id}`, {
        habitacion_id: habitacionIdFinal
      }, {
        headers: { Authorization: `Bearer ${token}` }
      });
      
      console.log(`   Nueva habitación: ID=${response.data.habitacion_id}, Número=${response.data.habitacion_numero}`);

      // Recargar las reservas desde el backend para obtener los datos actualizados
      const res = await axios.get(`${API_BASE_URL}/reservas`, {
        headers: { Authorization: `Bearer ${token}` }
      });
      setReservas(res.data);
      setReservasFiltradas(res.data);
      
      setMostrarCambiarHabitacion(false);
      setReservaCambiarHabitacion(null);
      setNuevaHabitacion("");
      alert("Habitación cambiada correctamente");
    } catch (error) {
      console.error("Error al cambiar habitación:", error);
      const mensaje = error.response?.data?.detail || error.message;
      alert("Error al cambiar habitación: " + mensaje);
    } finally {
      setCargandoHabitaciones(false);
    }
  };

  const eliminarReserva = async () => {
    try {
      const token = localStorage.getItem(TOKEN_KEY);
      await axios.delete(`${API_BASE_URL}/reservas/${reservaEliminarId}`, {
        headers: { Authorization: `Bearer ${token}` }
      });
      
      // Actualizar el estado local
      const nuevasReservas = reservas.filter(r => r.id !== reservaEliminarId);
      setReservas(nuevasReservas);
      setReservasFiltradas(nuevasReservas);
      
      setMostrarConfirmEliminar(false);
      setReservaEliminarId(null);
      
      alert("Reserva cancelada correctamente");
    } catch (error) {
      console.error("Error al eliminar reserva:", error);
      const mensaje = error.response?.data?.detail || error.message;
      alert("Error al cancelar la reserva: " + mensaje);
    }
  };

  // Función para filtrar reservas
  useEffect(() => {
    let filtradas = reservas;

    // Filtro por texto (cliente o habitación)
    if (filtroTexto) {
      filtradas = filtradas.filter(reserva => 
        reserva.nombre_huesped?.toLowerCase().includes(filtroTexto.toLowerCase()) ||
        reserva.cliente_id?.toString().includes(filtroTexto) ||
        reserva.habitacion_id?.toString().includes(filtroTexto)
      );
    }

    // Filtro por estado
    if (filtroEstado !== "todas") {
      filtradas = filtradas.filter(reserva => {
        const estado = obtenerEstadoReserva(reserva);
        // Si se filtra por "completada", incluir también "finalizada"
        if (filtroEstado === "completada") {
          return estado === "completada" || estado === "finalizada";
        }
        return estado === filtroEstado;
      });
    }

    // Filtro por rango de fecha de check-in (desde / hasta, ambos opcionales)
    if (filtroFechaDesde || filtroFechaHasta) {
      filtradas = filtradas.filter(reserva => {
        const fechaReserva = obtenerFechaISOArgentina(reserva.fecha_checkin);
        if (!fechaReserva) return false;
        if (filtroFechaDesde && fechaReserva < filtroFechaDesde) return false;
        if (filtroFechaHasta && fechaReserva > filtroFechaHasta) return false;
        return true;
      });
    }

    setReservasFiltradas(filtradas);
    setPaginaActual(1); // Resetear página al filtrar
  }, [reservas, filtroTexto, filtroEstado, filtroFechaDesde, filtroFechaHasta]);

  const getEstadoColor = (estado) => {
    switch (estado) {
      case "pendiente":
        return "bg-gradient-to-r from-amber-50 to-amber-100 text-amber-800 border-amber-300 shadow-sm";
      case "activa":
        return "bg-gradient-to-r from-blue-50 to-blue-100 text-blue-800 border-blue-300 shadow-sm";
      case "completada":
      case "finalizada":
        return "bg-gradient-to-r from-green-50 to-green-100 text-green-800 border-green-300 shadow-sm";
      case "cancelada":
        return "bg-gradient-to-r from-red-50 to-red-100 text-red-800 border-red-300 shadow-sm";
      default:
        return "bg-gradient-to-r from-slate-50 to-slate-100 text-slate-800 border-slate-300 shadow-sm";
    }
  };

  const getEstadoIcon = (estado) => {
    switch (estado) {
      case "pendiente":
        return <Clock className="w-4 h-4" />;
      case "activa":
        return <CheckCircle className="w-4 h-4" />;
      case "completada":
      case "finalizada":
        return <CheckCircle className="w-4 h-4" />;
      case "cancelada":
        return <XCircle className="w-4 h-4" />;
      default:
        return <AlertCircle className="w-4 h-4" />;
    }
  };

  const exportarCSV = () => {
    const csv = [
      ["ID", "Cliente", "Habitación", "Check-in", "Check-out", "Estado", "Total"],
      ...reservasFiltradas.map(r => [
        r.id,
        r.nombre_huesped || r.cliente_id,
        r.habitacion_numero || r.habitacion_id,
        formatearSoloFecha(r.fecha_checkin),
        formatearSoloFecha(r.fecha_checkout),
        obtenerEstadoReserva(r),
        r.total_estadia || "N/A"
      ])
    ].map(row => row.join(",")).join("\n");

    const blob = new Blob([csv], { type: "text/csv" });
    const url = window.URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `reservas_${obtenerHoyArgentinaISO()}.csv`;
    a.click();
  };

  // Estadísticas rápidas
  const estadisticas = {
    total: reservas.length,
    pendientes: reservas.filter(r => obtenerEstadoReserva(r) === "pendiente").length,
    activas: reservas.filter(r => obtenerEstadoReserva(r) === "activa").length,
    completadas: reservas.filter(r => {
      const estado = obtenerEstadoReserva(r);
      return estado === "completada" || estado === "finalizada";
    }).length,
    canceladas: reservas.filter(r => obtenerEstadoReserva(r) === "cancelada").length,
  };

  return (
    <AppLayout
      role="empleado"
      pageTitle="Ver Reservas"
      topbarActions={
        <div className="flex items-center gap-2">
          <button
            onClick={exportarCSV}
            className="flex items-center gap-2 px-3 py-2 rounded-xl font-semibold text-sm transition-colors text-white"
            style={{ backgroundColor: '#16a34a' }}
            onMouseEnter={e => e.currentTarget.style.backgroundColor = '#15803d'}
            onMouseLeave={e => e.currentTarget.style.backgroundColor = '#16a34a'}
          >
            <span className="material-symbols-outlined text-[18px]">download</span>
            Exportar CSV
          </button>
          <button
            onClick={() => navigate('/reservas-dia')}
            className="flex items-center gap-2 px-3 py-2 bg-primary-container hover:bg-primary text-white rounded-xl font-semibold text-sm transition-colors"
          >
            <span className="material-symbols-outlined text-[18px]">add</span>
            Nueva Reserva
          </button>
        </div>
      }
    >
      <div className="space-y-6 max-w-7xl mx-auto">

        {/* Estadísticas */}
        {cargando ? (
          <div className="mb-8">
            <SkeletonStats />
          </div>
        ) : (
          <div className="grid grid-cols-2 md:grid-cols-4 gap-4 mb-8">
            <div className="bg-white rounded-xl shadow-lg p-4 border border-slate-200 hover:shadow-xl transition-shadow duration-200">
              <div className="flex items-center gap-3">
                <div className="bg-blue-100 p-2 rounded-lg">
                  <Calendar className="w-6 h-6 text-blue-600" />
                </div>
                <div>
                  <p className="text-sm text-slate-600 font-medium">Total</p>
                  <p className="text-2xl font-bold text-slate-800">{estadisticas.total}</p>
                </div>
              </div>
            </div>
            
            <div className="bg-white rounded-xl shadow-lg p-4 border border-slate-200 hover:shadow-xl transition-shadow duration-200">
              <div className="flex items-center gap-3">
                <div className="bg-amber-100 p-2 rounded-lg">
                  <Clock className="w-6 h-6 text-amber-600" />
                </div>
                <div>
                  <p className="text-sm text-amber-600 font-medium">Pendientes</p>
                  <p className="text-2xl font-bold text-amber-700">{estadisticas.pendientes}</p>
                </div>
              </div>
            </div>
            
            <div className="bg-white rounded-xl shadow-lg p-4 border border-slate-200 hover:shadow-xl transition-shadow duration-200">
              <div className="flex items-center gap-3">
                <div className="bg-green-100 p-2 rounded-lg">
                  <CheckCircle className="w-6 h-6 text-green-600" />
                </div>
                <div>
                  <p className="text-sm text-green-600 font-medium">Activas</p>
                  <p className="text-2xl font-bold text-green-700">{estadisticas.activas}</p>
                </div>
              </div>
            </div>
            
            <div className="bg-white rounded-xl shadow-lg p-4 border border-slate-200 hover:shadow-xl transition-shadow duration-200">
              <div className="flex items-center gap-3">
                <div className="bg-green-100 p-2 rounded-lg">
                  <CheckCircle className="w-6 h-6 text-green-600" />
                </div>
                <div>
                  <p className="text-sm text-green-600 font-medium">Completadas</p>
                  <p className="text-2xl font-bold text-green-700">{estadisticas.completadas}</p>
                </div>
              </div>
            </div>
            
            <div className="bg-white rounded-xl shadow-lg p-4 border border-slate-200 hover:shadow-xl transition-shadow duration-200">
              <div className="flex items-center gap-3">
                <div className="bg-red-100 p-2 rounded-lg">
                  <XCircle className="w-6 h-6 text-red-600" />
                </div>
                <div>
                  <p className="text-sm text-red-600 font-medium">Canceladas</p>
                  <p className="text-2xl font-bold text-red-700">{estadisticas.canceladas}</p>
                </div>
              </div>
            </div>
          </div>
        )}

        {/* Filtros */}
        <div className="bg-white rounded-2xl shadow-lg p-6 mb-8 border border-slate-200 animate-slide-up">
          <div className="flex items-center gap-2 mb-4">
            <div className="bg-blue-100 p-2 rounded-lg">
              <Filter className="w-5 h-5 text-blue-600" />
            </div>
            <h3 className="text-lg font-semibold text-slate-800">Filtros</h3>
          </div>
          
          <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-4 gap-4">
            {/* Búsqueda por texto */}
            <div>
              <label className="block text-sm font-medium text-slate-700 mb-2">
                Buscar por cliente o habitación
              </label>
              <div className="relative">
                <Search className="absolute left-3 top-1/2 transform -translate-y-1/2 w-5 h-5 text-slate-400" />
                <input
                  type="text"
                  placeholder="Buscar..."
                  value={filtroTexto}
                  onChange={(e) => setFiltroTexto(e.target.value)}
                  className="w-full bg-slate-50 border border-slate-300 rounded-xl pl-12 pr-4 py-3 text-slate-700 focus:outline-none focus:ring-2 focus:ring-blue-500 focus:border-transparent placeholder-slate-400 transition-all duration-200 hover:border-slate-400"
                />
              </div>
            </div>

            {/* Filtro por estado */}
            <div>
              <label className="block text-sm font-medium text-slate-700 mb-2">
                Estado de la reserva
              </label>
              <select
                value={filtroEstado}
                onChange={(e) => setFiltroEstado(e.target.value)}
                className="w-full bg-slate-50 border border-slate-300 rounded-xl px-4 py-3 text-slate-700 focus:outline-none focus:ring-2 focus:ring-blue-500 focus:border-transparent transition-all duration-200 hover:border-slate-400 cursor-pointer"
              >
                <option value="todas">Todas las reservas</option>
                <option value="pendiente">Pendientes</option>
                <option value="activa">Activas</option>
                <option value="completada">Completadas</option>
                <option value="cancelada">Canceladas</option>
              </select>
            </div>

            {/* Filtro por fecha — desde */}
            <div>
              <label className="block text-sm font-medium text-slate-700 mb-2">
                Check-in desde
              </label>
              <input
                type="date"
                value={filtroFechaDesde}
                max={filtroFechaHasta || undefined}
                onChange={(e) => setFiltroFechaDesde(e.target.value)}
                className="w-full bg-slate-50 border border-slate-300 rounded-xl px-4 py-3 text-slate-700 focus:outline-none focus:ring-2 focus:ring-blue-500 focus:border-transparent transition-all duration-200 hover:border-slate-400 cursor-pointer"
              />
            </div>

            {/* Filtro por fecha — hasta */}
            <div>
              <label className="block text-sm font-medium text-slate-700 mb-2">
                Check-in hasta
              </label>
              <input
                type="date"
                value={filtroFechaHasta}
                min={filtroFechaDesde || undefined}
                onChange={(e) => setFiltroFechaHasta(e.target.value)}
                className="w-full bg-slate-50 border border-slate-300 rounded-xl px-4 py-3 text-slate-700 focus:outline-none focus:ring-2 focus:ring-blue-500 focus:border-transparent transition-all duration-200 hover:border-slate-400 cursor-pointer"
              />
            </div>
          </div>

          {/* Atajos rápidos de fecha */}
          <div className="flex flex-wrap gap-2 mt-3">
            <button
              onClick={() => {
                const [y, m] = obtenerHoyArgentinaISO().split('-');
                const ultimoDia = String(new Date(Number(y), Number(m), 0).getDate()).padStart(2, '0');
                setFiltroFechaDesde(`${y}-${m}-01`);
                setFiltroFechaHasta(`${y}-${m}-${ultimoDia}`);
              }}
              className="px-3 py-1.5 text-xs font-medium bg-blue-50 text-blue-700 hover:bg-blue-100 rounded-lg transition-all duration-200 border border-blue-200"
            >
              Este mes
            </button>
            <button
              onClick={() => {
                const [y, m] = obtenerHoyArgentinaISO().split('-').map(Number);
                const primero = new Date(y, m - 2, 1);
                const ultimo = new Date(y, m - 1, 0);
                const fmt = (date) => `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, '0')}-${String(date.getDate()).padStart(2, '0')}`;
                setFiltroFechaDesde(fmt(primero));
                setFiltroFechaHasta(fmt(ultimo));
              }}
              className="px-3 py-1.5 text-xs font-medium bg-blue-50 text-blue-700 hover:bg-blue-100 rounded-lg transition-all duration-200 border border-blue-200"
            >
              Mes pasado
            </button>
            <button
              onClick={() => {
                const fecha = obtenerHoyArgentinaISO();
                setFiltroFechaDesde(fecha);
                setFiltroFechaHasta(fecha);
              }}
              className="px-3 py-1.5 text-xs font-medium bg-blue-50 text-blue-700 hover:bg-blue-100 rounded-lg transition-all duration-200 border border-blue-200"
            >
              Hoy
            </button>
          </div>

          {/* Botón limpiar filtros */}
          {(filtroTexto || filtroEstado !== "todas" || filtroFechaDesde || filtroFechaHasta) && (
            <button
              onClick={() => {
                setFiltroTexto("");
                setFiltroEstado("todas");
                setFiltroFechaDesde("");
                setFiltroFechaHasta("");
              }}
              className="mt-4 px-4 py-2 text-sm text-slate-600 hover:text-slate-800 hover:bg-slate-100 rounded-lg transition-all duration-200"
            >
              Limpiar filtros
            </button>
          )}
        </div>

        {/* Tabla de reservas */}
        <div className="bg-white rounded-2xl shadow-lg border border-slate-200 overflow-hidden">
          <div className="p-6 border-b border-slate-200">
            <div className="flex items-center justify-between">
              <h3 className="text-xl font-semibold text-slate-800 flex items-center gap-2">
                <Calendar className="w-6 h-6 text-blue-600" />
                Reservas ({reservasFiltradas.length})
              </h3>
            </div>
          </div>

          {cargando ? (
            <div className="p-8">
              <SkeletonTable rows={5} columns={8} />
            </div>
          ) : reservasFiltradas.length === 0 ? (
            <EmptyState
              icon={Calendar}
              title="No se encontraron reservas"
              description={filtroTexto || filtroEstado !== "todas" || filtroFechaDesde || filtroFechaHasta
                ? "Intenta ajustar los filtros para ver más resultados"
                : "Aún no hay reservas registradas en el sistema"}
            />
          ) : (
            <>
            <div className="overflow-x-auto">
              <table className="w-full">
                <thead className="bg-gradient-to-r from-slate-50 to-slate-100 border-b-2 border-slate-200">
                  <tr>
                    <th className="px-6 py-4 text-left text-xs font-bold text-slate-700 uppercase tracking-wider">ID</th>
                    <th className="px-6 py-4 text-left text-xs font-bold text-slate-700 uppercase tracking-wider">Cliente</th>
                    <th className="px-6 py-4 text-left text-xs font-bold text-slate-700 uppercase tracking-wider">Habitación</th>
                    <th className="px-6 py-4 text-left text-xs font-bold text-slate-700 uppercase tracking-wider">Check-in</th>
                    <th className="px-6 py-4 text-left text-xs font-bold text-slate-700 uppercase tracking-wider">Check-out</th>
                    <th className="px-6 py-4 text-left text-xs font-bold text-slate-700 uppercase tracking-wider">Estado</th>
                    <th className="px-6 py-4 text-left text-xs font-bold text-slate-700 uppercase tracking-wider">Total</th>
                    <th className="px-6 py-4 text-left text-xs font-bold text-slate-700 uppercase tracking-wider">Acciones</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-200">
                  {reservasFiltradas
                    .slice((paginaActual - 1) * ITEMS_POR_PAGINA, paginaActual * ITEMS_POR_PAGINA)
                    .map((reserva) => {
                    const estado = obtenerEstadoReserva(reserva);
                    return (
                      <tr key={reserva.id} className="hover:bg-slate-50 transition-colors duration-200">
                        <td className="px-6 py-4">
                          <span className="text-sm font-medium text-slate-900">#{reserva.id}</span>
                        </td>
                        <td className="px-6 py-4">
                          <div className="flex items-center gap-2">
                            <User className="w-4 h-4 text-slate-500" />
                            <span className="text-sm text-slate-900">
                              {reserva.nombre_huesped || `Cliente ${reserva.cliente_id}`}
                            </span>
                            {/* Se le cobra el extra desde siempre, pero el dato
                                se tiraba y la mascota era sorpresa al llegar. */}
                            {reserva.mascota && (
                              <span
                                title="Viaja con mascota"
                                className="inline-flex items-center px-1.5 py-0.5 rounded text-xs bg-amber-100 text-amber-800"
                              >
                                🐾
                              </span>
                            )}
                          </div>
                        </td>
                        <td className="px-6 py-4">
                          <div className="flex items-center gap-2">
                            <Home className="w-4 h-4 text-slate-500" />
                            <span className="text-sm font-medium text-slate-900">
                              Habitación {reserva.habitacion_numero || reserva.habitacion_id}
                            </span>
                          </div>
                        </td>
                        <td className="px-6 py-4">
                          <div className="flex items-center gap-2">
                            <CalendarDays className="w-4 h-4 text-slate-500" />
                            <span className="text-sm text-slate-700">
                              {formatearSoloFecha(reserva.fecha_checkin)}
                            </span>
                          </div>
                        </td>
                        <td className="px-6 py-4">
                          <div className="flex items-center gap-2">
                            <CalendarDays className="w-4 h-4 text-slate-500" />
                            <span className="text-sm text-slate-700">
                              {formatearSoloFecha(reserva.fecha_checkout)}
                            </span>
                          </div>
                        </td>
                        <td className="px-6 py-4">
                          <span className={`inline-flex items-center gap-2 px-3 py-1.5 rounded-full text-xs font-semibold border shadow-sm transition-all duration-200 hover:scale-105 ${getEstadoColor(estado)}`}>
                            {getEstadoIcon(estado)}
                            {estado === "finalizada" ? "Completada" : estado.charAt(0).toUpperCase() + estado.slice(1)}
                          </span>
                        </td>
                        <td className="px-6 py-4">
                          {reserva.total_estadia ? (
                            <div className="flex items-center gap-1.5">
                              <div className="bg-green-100 p-1.5 rounded-lg">
                                <DollarSign className="w-4 h-4 text-green-600" />
                              </div>
                              <span className="text-sm font-bold text-green-700">
                                ${reserva.total_estadia.toLocaleString()}
                              </span>
                            </div>
                          ) : (
                            <span className="text-sm text-slate-400">N/A</span>
                          )}
                        </td>
                        <td className="px-6 py-4">
                          <div className="flex items-center gap-2">
                            <button
                              onClick={() => abrirDetalles(reserva)}
                              className="p-2 text-blue-600 hover:text-blue-800 hover:bg-blue-100 rounded-lg transition-all duration-200 hover:scale-110 active:scale-95"
                              title="Ver detalles completos"
                            >
                              <Eye className="w-4 h-4" />
                            </button>
                            <button
                              onClick={() => abrirCambiarHabitacion(reserva)}
                              className="p-2 text-green-600 hover:text-green-800 hover:bg-green-100 rounded-lg transition-all duration-200 hover:scale-110 active:scale-95"
                              title="Cambiar habitación"
                            >
                              <RefreshCw className="w-4 h-4" />
                            </button>
                            {estado !== "cancelada" && (
                              <button
                                onClick={() => abrirConfirmEliminar(reserva.id)}
                                className="p-2 text-red-600 hover:text-red-800 hover:bg-red-100 rounded-lg transition-all duration-200 hover:scale-110 active:scale-95"
                                title="Cancelar reserva"
                              >
                                <Trash2 className="w-4 h-4" />
                              </button>
                            )}
                            {estado === "cancelada" && (
                              <span className="text-xs text-red-600 font-medium">Cancelada</span>
                            )}
                          </div>
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
            {reservasFiltradas.length > ITEMS_POR_PAGINA && (
              <div className="flex items-center justify-between px-6 py-4 border-t border-slate-200">
                <p className="text-sm text-slate-500">
                  Mostrando {((paginaActual - 1) * ITEMS_POR_PAGINA) + 1}–{Math.min(paginaActual * ITEMS_POR_PAGINA, reservasFiltradas.length)} de {reservasFiltradas.length} reservas
                </p>
                <div className="flex items-center gap-2">
                  <button
                    onClick={() => setPaginaActual(p => Math.max(1, p - 1))}
                    disabled={paginaActual === 1}
                    className="px-3 py-1.5 text-sm border border-slate-300 rounded-lg disabled:opacity-40 hover:bg-slate-50 transition-colors"
                  >
                    ← Anterior
                  </button>
                  <span className="text-sm font-medium text-slate-700 px-2">
                    Página {paginaActual} de {Math.ceil(reservasFiltradas.length / ITEMS_POR_PAGINA)}
                  </span>
                  <button
                    onClick={() => setPaginaActual(p => Math.min(Math.ceil(reservasFiltradas.length / ITEMS_POR_PAGINA), p + 1))}
                    disabled={paginaActual === Math.ceil(reservasFiltradas.length / ITEMS_POR_PAGINA)}
                    className="px-3 py-1.5 text-sm border border-slate-300 rounded-lg disabled:opacity-40 hover:bg-slate-50 transition-colors"
                  >
                    Siguiente →
                  </button>
                </div>
              </div>
            )}
            </>
          )}
        </div>
      </div>

      {/* Modal de confirmación para eliminar/cancelar reserva */}
      <ConfirmModal
        isOpen={mostrarConfirmEliminar}
        onClose={() => {
          setMostrarConfirmEliminar(false);
          setReservaEliminarId(null);
        }}
        onConfirm={eliminarReserva}
        title="Cancelar/Eliminar Reserva"
        message="¿Estás seguro de que deseas cancelar y eliminar esta reserva? Esta acción no se puede deshacer."
        confirmText="Sí, cancelar"
        cancelText="No, mantener"
        type="danger"
      />

      {/* Modal de detalles de la reserva */}
      <Modal
        isOpen={mostrarDetalles}
        onClose={() => {
          setMostrarDetalles(false);
          setReservaDetalle(null);
        }}
        title={`Detalles de la Reserva #${reservaDetalle?.id}`}
        size="lg"
      >
        {reservaDetalle && (
          <div className="space-y-6">
            {/* Información básica */}
            <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
              <div className="bg-blue-50 p-4 rounded-xl border border-blue-200">
                <div className="flex items-center justify-between mb-2">
                  <div className="flex items-center gap-2">
                    <User className="w-5 h-5 text-blue-600" />
                    <h3 className="text-sm font-semibold text-blue-700">Cliente</h3>
                  </div>
                  {reservaDetalle.cliente_celular && (
                    <a
                      href={`https://wa.me/${reservaDetalle.cliente_celular.replace(/\D/g, '')}?text=Hola%20${encodeURIComponent(reservaDetalle.cliente_nombre || reservaDetalle.nombre_huesped || '')}%2C%20te%20contacto%20por%20tu%20reserva%20%23${reservaDetalle.id}`}
                      target="_blank"
                      rel="noopener noreferrer"
                      className="flex items-center gap-1 px-3 py-1.5 bg-green-500 hover:bg-green-600 text-white rounded-lg text-sm font-medium transition-all duration-200 shadow-sm hover:shadow-md"
                      title="Abrir WhatsApp"
                    >
                      <MessageCircle className="w-4 h-4" />
                      WhatsApp
                    </a>
                  )}
                </div>
                <p className="text-lg font-medium text-slate-900">
                  {reservaDetalle.nombre_huesped || reservaDetalle.cliente_nombre || `Cliente #${reservaDetalle.cliente_id}`}
                </p>
                {reservaDetalle.cliente_id && (
                  <p className="text-sm text-slate-600 mt-1">ID Cliente: {reservaDetalle.cliente_id}</p>
                )}
                {reservaDetalle.cliente_celular && (
                  <p className="text-sm text-slate-600 mt-1">Tel: {reservaDetalle.cliente_celular}</p>
                )}
              </div>

              <div className="bg-green-50 p-4 rounded-xl border border-green-200">
                <div className="flex items-center gap-2 mb-2">
                  <Home className="w-5 h-5 text-green-600" />
                  <h3 className="text-sm font-semibold text-green-700">Habitación</h3>
                </div>
                <p className="text-lg font-medium text-slate-900">
                  Habitación {reservaDetalle.habitacion_numero || reservaDetalle.habitacion_id}
                </p>
              </div>
            </div>

            {/* Fechas */}
            <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
              <div className="bg-purple-50 p-4 rounded-xl border border-purple-200">
                <div className="flex items-center gap-2 mb-2">
                  <CalendarDays className="w-5 h-5 text-purple-600" />
                  <h3 className="text-sm font-semibold text-purple-700">Check-in</h3>
                </div>
                <p className="text-lg font-medium text-slate-900">
                  {formatearFechaLarga(reservaDetalle.fecha_checkin)}
                </p>
                <p className="text-sm text-slate-600 mt-1">
                  {formatearSoloHora(reservaDetalle.fecha_checkin)}
                </p>
              </div>

              <div className="bg-orange-50 p-4 rounded-xl border border-orange-200">
                <div className="flex items-center gap-2 mb-2">
                  <CalendarDays className="w-5 h-5 text-orange-600" />
                  <h3 className="text-sm font-semibold text-orange-700">Check-out</h3>
                </div>
                <p className="text-lg font-medium text-slate-900">
                  {formatearFechaLarga(reservaDetalle.fecha_checkout)}
                </p>
                <p className="text-sm text-slate-600 mt-1">
                  {formatearSoloHora(reservaDetalle.fecha_checkout)}
                </p>
              </div>
            </div>

            {/* Estado y origen */}
            <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
              <div className="bg-slate-50 p-4 rounded-xl border border-slate-200">
                <h3 className="text-sm font-semibold text-slate-700 mb-2">Estado</h3>
                <span className={`inline-flex items-center gap-2 px-3 py-1 rounded-full text-sm font-medium border ${getEstadoColor(obtenerEstadoReserva(reservaDetalle))}`}>
                  {getEstadoIcon(obtenerEstadoReserva(reservaDetalle))}
                  {obtenerEstadoReserva(reservaDetalle) === "finalizada" ? "Completada" : obtenerEstadoReserva(reservaDetalle).charAt(0).toUpperCase() + obtenerEstadoReserva(reservaDetalle).slice(1)}
                </span>
              </div>

              <div className="bg-slate-50 p-4 rounded-xl border border-slate-200">
                <h3 className="text-sm font-semibold text-slate-700 mb-2">Origen</h3>
                <p className="text-base font-medium text-slate-900">
                  {reservaDetalle.origen ? (
                    <span className="capitalize">{reservaDetalle.origen}</span>
                  ) : (
                    <span className="text-slate-400">No especificado</span>
                  )}
                </p>
              </div>
            </div>

            {/* Información financiera */}
            <div className="bg-gradient-to-r from-green-50 to-emerald-50 p-6 rounded-xl border-2 border-green-200">
              <h3 className="text-lg font-bold text-green-800 mb-4 flex items-center gap-2">
                <DollarSign className="w-6 h-6" />
                Información Financiera
              </h3>
              <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
                <div>
                  <p className="text-sm text-green-700 font-medium mb-1">Seña</p>
                  <p className="text-2xl font-bold text-green-800">
                    ${reservaDetalle.seña?.toLocaleString() || "0"}
                  </p>
                </div>
                <div>
                  <p className="text-sm text-green-700 font-medium mb-1">Total Estadía</p>
                  <p className="text-2xl font-bold text-green-800">
                    ${reservaDetalle.total_estadia?.toLocaleString() || "0"}
                  </p>
                </div>
                {/* Dos datos distintos que antes venían en un solo campo:
                    "Seña Recibida" se mostraba como si fuera una forma de
                    pagar, al lado de "efectivo". */}
                <div>
                  <p className="text-sm text-green-700 font-medium mb-1">Estado del cobro</p>
                  <p className="text-lg font-semibold text-green-800">
                    {reservaDetalle.estado_pago || "Sin registrar"}
                  </p>
                </div>
                <div>
                  <p className="text-sm text-green-700 font-medium mb-1">Cómo pagó</p>
                  <p className="text-lg font-semibold text-green-800 capitalize">
                    {reservaDetalle.medio_pago || "No especificado"}
                  </p>
                </div>
              </div>
              {reservaDetalle.total_estadia && reservaDetalle.seña && (
                <div className="mt-4 pt-4 border-t border-green-200">
                  <div className="flex justify-between items-center">
                    <span className="text-sm text-green-700 font-medium">Saldo Pendiente</span>
                    <span className="text-xl font-bold text-green-800">
                      ${(reservaDetalle.total_estadia - reservaDetalle.seña).toLocaleString()}
                    </span>
                  </div>
                </div>
              )}
            </div>

            {/* Información adicional si existe */}
            {(reservaDetalle.origen === "web" || reservaDetalle.origen === "whatsapp") && (
              <div className="bg-amber-50 p-4 rounded-xl border border-amber-200">
                <h3 className="text-sm font-semibold text-amber-700 mb-2">Notas Adicionales</h3>
                <p className="text-sm text-slate-700">
                  Esta reserva fue creada desde {reservaDetalle.origen === "web" ? "la página web" : "WhatsApp"}.
                  {reservaDetalle.origen === "web" && " Puede contener información adicional como email, teléfono, mascotas, etc."}
                </p>
              </div>
            )}

            {/* Botón para cambiar habitación */}
            {obtenerEstadoReserva(reservaDetalle) !== "cancelada" && (
              <div className="pt-4 border-t border-slate-200">
                <button
                  onClick={() => {
                    setMostrarDetalles(false);
                    abrirCambiarHabitacion(reservaDetalle);
                  }}
                  className="w-full flex items-center justify-center gap-2 px-6 py-3 bg-green-600 hover:bg-green-700 text-white rounded-xl font-medium transition-all duration-200 shadow-lg hover:shadow-xl"
                >
                  <RefreshCw className="w-5 h-5" />
                  Cambiar Habitación
                </button>
              </div>
            )}
          </div>
        )}
      </Modal>

      {/* Modal para cambiar habitación */}
      <Modal
        isOpen={mostrarCambiarHabitacion}
        onClose={() => {
          setMostrarCambiarHabitacion(false);
          setReservaCambiarHabitacion(null);
          setNuevaHabitacion("");
        }}
        title="Cambiar Habitación"
        size="md"
      >
        {reservaCambiarHabitacion && (
          <div className="space-y-4">
            <div className="bg-blue-50 p-4 rounded-xl border border-blue-200">
              <p className="text-sm text-blue-700 font-medium mb-2">Reserva #{reservaCambiarHabitacion.id}</p>
              <p className="text-base text-slate-900">
                <strong>Cliente:</strong> {reservaCambiarHabitacion.nombre_huesped || `Cliente ${reservaCambiarHabitacion.cliente_id}`}
              </p>
              <p className="text-sm text-slate-600 mt-1">
                <strong>Habitación actual:</strong> {
                  (() => {
                    const habActual = habitaciones.find(h => h.id === reservaCambiarHabitacion.habitacion_id);
                    return habActual ? `Habitación ${habActual.numero}` : `ID ${reservaCambiarHabitacion.habitacion_id}`;
                  })()
                }
              </p>
              <p className="text-sm text-slate-600">
                <strong>Fechas:</strong> {formatearSoloFecha(reservaCambiarHabitacion.fecha_checkin)} - {formatearSoloFecha(reservaCambiarHabitacion.fecha_checkout)}
              </p>
            </div>

            <div>
              <label className="block text-sm font-medium text-slate-700 mb-2">
                Nueva Habitación *
              </label>
              <div className="relative">
                <Home className="absolute left-3 top-1/2 transform -translate-y-1/2 w-5 h-5 text-slate-400" />
                <select
                  value={nuevaHabitacion}
                  onChange={(e) => setNuevaHabitacion(e.target.value)}
                  className="w-full bg-slate-50 border border-slate-300 rounded-xl pl-12 pr-4 py-3 text-slate-700 focus:outline-none focus:ring-2 focus:ring-green-500 focus:border-transparent"
                >
                  <option value="">Selecciona una habitación</option>
                  {(() => {
                    // Filtrar habitaciones disponibles (excluir la actual y verificar disponibilidad)
                    const habitacionActualId = reservaCambiarHabitacion.habitacion_id;
                    const fechaCheckin = new Date(reservaCambiarHabitacion.fecha_checkin);
                    const fechaCheckout = new Date(reservaCambiarHabitacion.fecha_checkout);
                    
                    const habitacionesDisponibles = habitaciones
                      .filter(h => {
                        // Excluir la habitación actual
                        if (h.id === habitacionActualId) return false;
                        
                        // Verificar que la habitación no esté ocupada en esas fechas
                        const estaOcupada = reservas.some(r => 
                          r.habitacion_id === h.id &&
                          r.id !== reservaCambiarHabitacion.id &&
                          r.estado !== "cancelada" &&
                          new Date(r.fecha_checkin) < fechaCheckout &&
                          new Date(r.fecha_checkout) > fechaCheckin
                        );
                        
                        return !estaOcupada;
                      })
                      .sort((a, b) => a.numero - b.numero);
                    
                    
                    return habitacionesDisponibles.map(habitacion => (
                      <option key={habitacion.id} value={habitacion.id}>
                        Habitación {habitacion.numero} - {habitacion.tipo} (Capacidad: {habitacion.capacidad} personas)
                      </option>
                    ));
                  })()}
                </select>
              </div>
              <p className="text-xs text-slate-500 mt-2 flex items-center gap-1">
                <AlertCircle className="w-4 h-4" />
                Se validará automáticamente que la habitación esté disponible en las fechas de la reserva
              </p>
            </div>

            <div className="flex gap-3 justify-end pt-4 border-t border-slate-200">
              <button
                onClick={() => {
                  setMostrarCambiarHabitacion(false);
                  setReservaCambiarHabitacion(null);
                  setNuevaHabitacion("");
                }}
                className="px-4 py-2 rounded-lg bg-slate-100 hover:bg-slate-200 text-slate-700 font-medium transition-colors"
              >
                Cancelar
              </button>
              <button
                onClick={cambiarHabitacion}
                disabled={!nuevaHabitacion || cargandoHabitaciones}
                className="px-4 py-2 rounded-lg bg-green-600 hover:bg-green-700 text-white font-medium transition-colors disabled:opacity-50 disabled:cursor-not-allowed flex items-center gap-2"
              >
                {cargandoHabitaciones ? (
                  <>
                    <div className="animate-spin rounded-full h-4 w-4 border-b-2 border-white"></div>
                    Cambiando...
                  </>
                ) : (
                  <>
                    <RefreshCw className="w-4 h-4" />
                    Cambiar Habitación
                  </>
                )}
              </button>
            </div>
          </div>
        )}
      </Modal>
    </AppLayout>
  );
}