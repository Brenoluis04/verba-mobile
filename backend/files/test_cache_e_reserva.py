"""Testes do cache das traduções/resumos e dos modelos de reserva. Nenhum gasta cota da IA."""

import shutil
import tempfile
import types
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, override_settings
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from .models import FileUpload, TraducaoSalva
from .tests import gemini_falso, pdf_com_texto
from .traducao import TAMANHO_PARTE, TraducaoErro, Tradutor, dividir_texto

User = get_user_model()
MEDIA_TEMP = tempfile.mkdtemp()


@override_settings(MEDIA_ROOT=MEDIA_TEMP, GEMINI_API_KEY="chave-de-teste")
class CacheTests(APITestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(MEDIA_TEMP, ignore_errors=True)

    def setUp(self):
        self.maria = User.objects.create_user("maria@email.com", password="SenhaForte#2026")
        self.joao = User.objects.create_user("joao@email.com", password="SenhaForte#2026")
        self.client.force_authenticate(self.maria)
        self.doc = FileUpload.objects.create(
            user=self.maria, nome_exib="Livro", categoria="PDF",
            conteudo=SimpleUploadedFile("a.pdf", pdf_com_texto("Hello world")),
        )

    def traduzir(self, **corpo):
        return self.client.post(reverse("files:traduzir", args=[self.doc.pk]), corpo, format="json")

    def resumir(self, **corpo):
        return self.client.post(reverse("files:resumir", args=[self.doc.pk]), corpo, format="json")

    # ------------------------------------------------ POST sem corpo / com null
    @patch("files.traducao.Tradutor._chamar_gemini", return_value="Olá mundo")
    def test_traduzir_com_corpo_null_nao_da_erro_500(self, ia):
        # É o que o front manda: api.post(url, null) -> corpo JSON "null" -> request.data = None.
        url = reverse("files:traduzir", args=[self.doc.pk])
        r = self.client.post(url, data="null", content_type="application/json")
        self.assertEqual(r.status_code, status.HTTP_200_OK, r.data)
        self.assertEqual(r.data["traducao"], "Olá mundo")

    @patch("files.traducao.Tradutor._chamar_gemini", return_value="Olá mundo")
    def test_traduzir_sem_nenhum_corpo(self, ia):
        r = self.client.post(reverse("files:traduzir", args=[self.doc.pk]))
        self.assertEqual(r.status_code, status.HTTP_200_OK, r.data)

    @patch("files.traducao.Resumidor._gerar", return_value="- resumo")
    def test_resumir_com_corpo_null_usa_o_tamanho_medio(self, ia):
        url = reverse("files:resumir", args=[self.doc.pk])
        r = self.client.post(url, data="null", content_type="application/json")
        self.assertEqual(r.status_code, status.HTTP_200_OK, r.data)
        self.assertEqual(r.data["tamanho"], "medio")

    # ------------------------------------------------------------- tradução
    @patch("files.traducao.Tradutor._chamar_gemini", return_value="Olá mundo")
    def test_segunda_traducao_vem_do_cache_sem_chamar_a_ia(self, ia):
        primeira = self.traduzir()
        segunda = self.traduzir()
        self.assertEqual(ia.call_count, 1)
        self.assertFalse(primeira.data["do_cache"])
        self.assertTrue(segunda.data["do_cache"])
        self.assertEqual(segunda.data["traducao"], "Olá mundo")
        self.assertEqual(segunda.data["id"], self.doc.pk)

    @patch("files.traducao.Tradutor._chamar_gemini", side_effect=["Velha", "Nova"])
    def test_refazer_pede_outra_traducao_e_substitui_a_guardada(self, ia):
        self.traduzir()
        r = self.traduzir(refazer=True)
        self.assertEqual(ia.call_count, 2)
        self.assertEqual(r.data["traducao"], "Nova")
        self.assertFalse(r.data["do_cache"])
        self.assertEqual(TraducaoSalva.objects.get(tipo="traducao").texto, "Nova")

    @patch("files.traducao.Tradutor._chamar_gemini", return_value="Olá mundo")
    def test_traducao_guardada_funciona_ate_sem_chave_e_sem_internet(self, ia):
        self.traduzir()
        with override_settings(GEMINI_API_KEY=""):
            r = self.traduzir()
        self.assertEqual(r.status_code, status.HTTP_200_OK)
        self.assertTrue(r.data["do_cache"])
        self.assertEqual(ia.call_count, 1)

    @patch("files.traducao.Tradutor._chamar_gemini")
    def test_erro_nao_fica_guardado(self, ia):
        ia.side_effect = TraducaoErro("limite", status=429)
        self.assertEqual(self.traduzir().status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertEqual(TraducaoSalva.objects.count(), 0)
        ia.side_effect = None
        ia.return_value = "Agora foi"
        self.assertEqual(self.traduzir().data["traducao"], "Agora foi")

    @patch("files.traducao.Tradutor._chamar_gemini", return_value="Segredo da Maria")
    def test_cache_de_um_usuario_nao_vaza_para_outro(self, ia):
        self.traduzir()
        self.client.force_authenticate(self.joao)
        self.assertEqual(self.traduzir().status_code, status.HTTP_404_NOT_FOUND)

    @patch("files.traducao.Tradutor._chamar_gemini", return_value="x")
    def test_apagar_o_arquivo_apaga_os_resultados_guardados(self, ia):
        self.traduzir()
        self.client.delete(reverse("files:detalhe", args=[self.doc.pk]))
        self.assertEqual(TraducaoSalva.objects.count(), 0)

    # ------------------------------------------------------------- resumo
    @patch("files.traducao.Resumidor._gerar", return_value="Resumo curto")
    def test_resumo_tambem_usa_cache(self, ia):
        self.resumir(tamanho="curto")
        r = self.resumir(tamanho="curto")
        self.assertEqual(ia.call_count, 1)
        self.assertTrue(r.data["do_cache"])
        self.assertEqual(r.data["resumo"], "Resumo curto")

    @patch("files.traducao.Resumidor._gerar", side_effect=["Curto", "Longo"])
    def test_cada_tamanho_de_resumo_tem_o_seu_cache(self, ia):
        self.resumir(tamanho="curto")
        r = self.resumir(tamanho="longo")
        self.assertEqual(ia.call_count, 2)
        self.assertEqual(r.data["resumo"], "Longo")
        self.assertEqual(TraducaoSalva.objects.count(), 2)

    @patch("files.traducao.Resumidor._gerar", return_value="x")
    def test_tamanho_invalido_continua_dando_400_e_nao_guarda(self, ia):
        r = self.resumir(tamanho="gigante")
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(TraducaoSalva.objects.count(), 0)

    @patch("files.traducao.Tradutor._chamar_gemini", return_value="Traducao")
    @patch("files.traducao.Resumidor._gerar", return_value="Resumo")
    def test_traducao_e_resumo_nao_se_misturam(self, resumo, traducao):
        self.traduzir()
        r = self.resumir()
        self.assertEqual(r.data["resumo"], "Resumo")
        self.assertFalse(r.data["do_cache"])


@override_settings(GEMINI_API_KEY="chave-de-teste", GEMINI_MODEL="m1", GEMINI_MODELOS_RESERVA=["m2", "m3"])
class ModelosDeReservaTests(APITestCase):
    def rodar(self, comportamento, texto="Hello"):
        """comportamento(modelo) devolve texto ou lança o erro; devolve (resultado, modelos_chamados)."""
        chamados = []
        with gemini_falso(lambda model, contents: self._responder(model, chamados, comportamento)) as APIError:
            self.APIError = APIError
            try:
                resultado = Tradutor(texto).traduzir()
            except TraducaoErro as erro:
                resultado = erro
        return resultado, chamados

    def _responder(self, modelo, chamados, comportamento):
        chamados.append(modelo)
        r = comportamento(modelo, self.APIError)
        if isinstance(r, Exception):
            raise r
        return types.SimpleNamespace(text=r)

    def test_sem_cota_no_principal_usa_a_reserva(self):
        r, chamados = self.rodar(lambda m, E: E(429) if m == "m1" else "Olá")
        self.assertEqual(r, "Olá")
        self.assertEqual(chamados, ["m1", "m2"])

    def test_modelo_inexistente_usa_a_proxima_reserva(self):
        r, chamados = self.rodar(lambda m, E: E(404) if m in ("m1", "m2") else "Olá")
        self.assertEqual(r, "Olá")
        self.assertEqual(chamados, ["m1", "m2", "m3"])

    def test_modelo_fora_do_ar_usa_a_reserva(self):
        with patch("files.traducao.time.sleep"):
            r, chamados = self.rodar(lambda m, E: E(503) if m == "m1" else "Olá")
        self.assertEqual(r, "Olá")
        self.assertEqual(chamados, ["m1", "m1", "m1", "m2"])  # 3 tentativas no m1, depois o m2

    def test_todos_sem_cota_da_429(self):
        r, chamados = self.rodar(lambda m, E: E(429))
        self.assertIsInstance(r, TraducaoErro)
        self.assertEqual(r.status, 429)
        self.assertEqual(chamados, ["m1", "m2", "m3"])

    def test_chave_recusada_nao_tenta_outros_modelos(self):
        r, chamados = self.rodar(lambda m, E: E(403))
        self.assertEqual(r.status, 503)
        self.assertIn("chave", r.mensagem)
        self.assertEqual(chamados, ["m1"])

    def test_sem_internet_nao_tenta_outros_modelos(self):
        r, chamados = self.rodar(lambda m, E: ConnectionError("sem rede"))
        self.assertEqual(r.status, 503)
        self.assertEqual(chamados, ["m1"])

    def test_proximas_partes_comecam_pelo_modelo_que_funcionou(self):
        texto = "\n\n".join(["palavra " * 1500] * 3)  # 3 parágrafos de 12 mil = 3 partes
        r, chamados = self.rodar(lambda m, E: E(429) if m == "m1" else "ok", texto)
        self.assertEqual(chamados, ["m1", "m2", "m2", "m2"])  # o m1 só é tentado uma vez
        self.assertEqual(r.count("ok"), 3)

    def test_modelo_repetido_na_reserva_e_ignorado(self):
        with override_settings(GEMINI_MODELOS_RESERVA=["m1", "m2", "m2"]):
            r, chamados = self.rodar(lambda m, E: E(429))
        self.assertEqual(chamados, ["m1", "m2"])


@override_settings(GEMINI_API_KEY="chave-de-teste", GEMINI_MODEL="m1", GEMINI_MODELOS_RESERVA=[])
class MensagemDoLimiteTests(APITestCase):
    def mensagem(self, detalhe):
        def gerar(model, contents):
            erro = self.APIError(429)
            erro.args = (detalhe,)
            raise erro

        with gemini_falso(gerar) as APIError:
            self.APIError = APIError
            with self.assertRaises(TraducaoErro) as ctx:
                Tradutor("Hello").traduzir()
        return ctx.exception.mensagem

    def test_limite_por_minuto_nao_diz_que_o_dia_acabou(self):
        m = self.mensagem("429 RESOURCE_EXHAUSTED quotaId: GenerateRequestsPerMinutePerProjectPerModel-FreeTier")
        self.assertIn("por minuto", m)
        self.assertNotIn("diário", m)

    def test_limite_diario_diz_diario(self):
        m = self.mensagem("429 RESOURCE_EXHAUSTED quotaId: GenerateRequestsPerDayPerProjectPerModel-FreeTier")
        self.assertIn("limite diário", m)

    def test_429_sem_detalhe_mantem_a_mensagem_antiga(self):
        self.assertIn("limite diário", self.mensagem("erro 429"))


class PartesMaioresTests(SimpleTestCase):
    def test_texto_de_60_mil_caracteres_vira_poucas_chamadas(self):
        texto = "\n\n".join(["palavra " * 100] * 75)  # ~60 mil caracteres
        partes = dividir_texto(texto)
        self.assertLessEqual(len(partes), 4)  # antes (partes de 6.000) eram 10 chamadas
        self.assertTrue(all(len(p) <= TAMANHO_PARTE for p in partes))
        self.assertEqual("".join("".join(partes).split()), "".join(texto.split()))
