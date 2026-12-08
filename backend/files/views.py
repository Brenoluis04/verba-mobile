from django.http import FileResponse
from pypdf import PdfReader
from pypdf.errors import PdfReadError
from rest_framework import generics, status
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.exceptions import NotFound
from rest_framework.response import Response


from .models import FileUpload, TraducaoSalva
from .serial import FileUploadSerializer, RenomearSerializer
from .traducao import TAMANHOS_RESUMO, Resumidor, Tradutor, TraducaoErro


def _corpo(request):
    """Corpo da requisição como dicionário.

    O front pode mandar o POST sem corpo ou com `null`; nesses casos `request.data` é None
    e chamar `.get()` nele dava erro 500. Aqui vira um dicionário vazio.
    """
    dados = request.data
    return dados if hasattr(dados, "get") else {}


def _quer_refazer(request):
    """{"refazer": true} ignora o resultado guardado e pede uma nova versão à IA."""
    return str(_corpo(request).get("refazer", "")).lower() in ("true", "1")


class MeusArquivosMixin:
    """Toda view daqui exige login e só enxerga arquivos do próprio usuário.

    Arquivo de outra pessoa responde 404 (e não 403) para não revelar que ele existe.
    """

    permission_classes = [IsAuthenticated]
    serializer_class = FileUploadSerializer

    def get_queryset(self):
        return FileUpload.objects.filter(user=self.request.user)


class FileUploadListCreateView(MeusArquivosMixin, generics.ListCreateAPIView):
    """GET /api/files/  -> lista os arquivos do usuário.
    POST /api/files/ (multipart: nome_exib, categoria, conteudo) -> envia um arquivo."""

    parser_classes = [MultiPartParser, FormParser]
    pagination_class = None  # o front aceita lista simples

    def perform_create(self, serializer):
        serializer.save(user=self.request.user)


class FileUploadDetailView(MeusArquivosMixin, generics.RetrieveUpdateDestroyAPIView):
    """GET /api/files/<id>/ -> dados do arquivo.
    PATCH /api/files/<id>/ (nome_exib) -> renomeia o documento.
    DELETE /api/files/<id>/ -> apaga o registro e o arquivo do disco."""

    http_method_names = ["get", "patch", "delete", "head", "options"]  # sem PUT

    def get_serializer_class(self):
        return RenomearSerializer if self.request.method == "PATCH" else FileUploadSerializer

    def perform_destroy(self, instance):
        instance.conteudo.delete(save=False)
        instance.delete()


class FileUploadDownloadView(MeusArquivosMixin, generics.GenericAPIView):
    """GET /api/files/<id>/download/ -> baixa o arquivo original."""

    def get(self, request, pk):
        arquivo = self.get_object()
        return FileResponse(arquivo.conteudo.open("rb"), as_attachment=True, filename=arquivo.nome_exib)

def extrair_texto_pdf(arquivo):
    """Devolve o texto de um PDF ('' se não houver texto). O Back 2 reutiliza."""
    leitor = PdfReader(arquivo)
    paginas = [(p.extract_text() or "").strip() for p in leitor.pages]
    return "\n\n".join(t for t in paginas if t)


def _abrir_conteudo(arquivo):
    """Abre o arquivo do disco; se sumiu, responde 404 em vez de erro 500."""
    try:
        return arquivo.conteudo.open("rb")
    except FileNotFoundError:
        raise NotFound("Arquivo não encontrado.")


class FileUploadArquivoView(MeusArquivosMixin, generics.GenericAPIView):
    """GET /api/files/<id>/arquivo/ -> entrega o PDF (só para o dono)."""

    def get(self, request, pk):
        arquivo = self.get_object()  # 404 se for de outro usuário
        if not arquivo.conteudo.name.lower().endswith(".pdf"):
            return Response(
                {"erro": "Este arquivo não é um PDF."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        # sem as_attachment: o Leitor exibe o PDF em vez de baixar
        return FileResponse(_abrir_conteudo(arquivo), content_type="application/pdf")


def _texto_do_pdf(arquivo):
    """Devolve (texto, None) ou (None, Response de erro). Usado por /texto/ e /traduzir/."""
    if not arquivo.conteudo.name.lower().endswith(".pdf"):
        return None, Response(
            {"erro": "Este arquivo não é um PDF."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    try:
        with _abrir_conteudo(arquivo) as f:
            texto = extrair_texto_pdf(f)
    except PdfReadError:
        return None, Response(
            {"erro": "Não foi possível ler este arquivo. Envie um PDF válido."},
            status=status.HTTP_422_UNPROCESSABLE_ENTITY,
        )

    if not texto.strip():
        return None, Response(
            {
                "erro": "Este PDF não tem texto selecionável (parece ser escaneado). "
                        "Envie um PDF com texto."
            },
            status=status.HTTP_422_UNPROCESSABLE_ENTITY,
        )
    return texto, None


class FileUploadTextoView(MeusArquivosMixin, generics.GenericAPIView):
    """GET /api/files/<id>/texto/ -> texto extraído do PDF (só para o dono)."""

    def get(self, request, pk):
        arquivo = self.get_object()  # 404 se for de outro usuário
        texto, erro = _texto_do_pdf(arquivo)
        if erro:
            return erro
        return Response({"id": arquivo.pk, "texto": texto})


class FileUploadTraduzirView(MeusArquivosMixin, generics.GenericAPIView):
    """POST /api/files/<id>/traduzir/ -> traduz o texto do PDF para português (Gemini).

    A tradução fica guardada: pedir de novo devolve a mesma, sem gastar a cota da IA
    ("do_cache": true). Para traduzir outra vez: {"refazer": true}.
    """

    def post(self, request, pk):
        arquivo = self.get_object()  # 404 se for de outro usuário
        refazer = _quer_refazer(request)

        if not refazer:
            guardada = TraducaoSalva.objects.filter(arquivo=arquivo, tipo="traducao").first()
            if guardada:
                return Response({"id": arquivo.pk, "traducao": guardada.texto, "do_cache": True})

        texto, erro = _texto_do_pdf(arquivo)
        if erro:
            return erro

        try:
            traducao = Tradutor(texto).traduzir()
        except TraducaoErro as e:
            return Response({"erro": e.mensagem}, status=e.status)

        TraducaoSalva.objects.update_or_create(
            arquivo=arquivo, tipo="traducao", defaults={"texto": traducao}
        )
        return Response({"id": arquivo.pk, "traducao": traducao, "do_cache": False})


class FileUploadResumirView(MeusArquivosMixin, generics.GenericAPIView):
    """POST /api/files/<id>/resumir/ (opcional: {"tamanho": "curto"|"medio"|"longo"})
    -> resumo do PDF em português (Gemini). Cada tamanho fica guardado separadamente
    (igual à tradução; {"refazer": true} pede um novo)."""

    def post(self, request, pk):
        arquivo = self.get_object()  # 404 se for de outro usuário
        tamanho = str(_corpo(request).get("tamanho") or "medio")
        tipo = f"resumo:{tamanho}"
        refazer = _quer_refazer(request)

        if tamanho in TAMANHOS_RESUMO and not refazer:
            guardado = TraducaoSalva.objects.filter(arquivo=arquivo, tipo=tipo).first()
            if guardado:
                return Response(
                    {"id": arquivo.pk, "tamanho": tamanho, "resumo": guardado.texto, "do_cache": True}
                )

        texto, erro = _texto_do_pdf(arquivo)
        if erro:
            return erro

        try:
            resumo = Resumidor(texto, tamanho).resumir()
        except TraducaoErro as e:
            return Response({"erro": e.mensagem}, status=e.status)

        TraducaoSalva.objects.update_or_create(arquivo=arquivo, tipo=tipo, defaults={"texto": resumo})
        return Response({"id": arquivo.pk, "tamanho": tamanho, "resumo": resumo, "do_cache": False})
