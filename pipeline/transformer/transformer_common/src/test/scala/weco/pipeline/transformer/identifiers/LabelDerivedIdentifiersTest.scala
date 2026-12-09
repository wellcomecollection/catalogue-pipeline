package weco.pipeline.transformer.identifiers

import org.scalatest.funspec.AnyFunSpec
import org.scalatest.matchers.should.Matchers

class LabelDerivedIdentifiersTest extends AnyFunSpec with Matchers {
  val identifiers = new LabelDerivedIdentifiers {}

  it(
    "removes whitespace that's added after we filter out non-ASCII characters"
  ) {
    // This comes from b16631614
    val label = "Miki\u0107, \u017delimir \u0110."
    val identifier =
      identifiers.identifierFromText(label = label, ontologyType = "Person")
    identifier.sourceIdentifier.value shouldBe "mikic, zelimir"
  }

  it("truncates label-derived identifiers to 255 characters") {
    // This comes from b28117293
    val label =
      "National Insurance Act, 1911 : explained, annotated and indexed, with appendices consisting of the Insurance Commissioners' official explanatory leaflets, Treasury regulations for the joint committee, tables of reserve values and voluntary contributions, regulations for procedure by the umpire, etc."
    val identifier =
      identifiers.identifierFromText(
        label = label,
        ontologyType = "Organisation"
      )

    // truncated at 255 chars
    identifier.sourceIdentifier.value shouldBe "national insurance act, 1911 : explained, annotated and indexed, with appendices consisting of the insurance commissioners' official explanatory leaflets, treasury regulations for the joint committee, tables of reserve values and voluntary contributions,"
  }

  describe("labels with no ASCII characters") {
    def valueOf(label: String): String =
      identifiers
        .identifierFromText(label = label, ontologyType = "Person")
        .sourceIdentifier
        .value

    it("hashes the label") {
      // Mirrors the Python test, so both transformers derive the same value.
      valueOf("測試名字") shouldBe
        "sha256:24210cee602f64215ab88cd90366fb781bb0659b47074359994958336a5a1fea"
    }

    it("keeps different labels distinct") {
      valueOf("測試名字") should not be valueOf("أسماء تجريبية")
      valueOf("أسماء تجريبية") should fullyMatch regex "\\p{ASCII}+"
    }

    it("ignores Unicode composition") {
      val composed = "\u0623\u0633\u0645\u0627\u0621"
      val decomposed = "\u0627\u0654\u0633\u0645\u0627\u0621"
      composed should not be decomposed
      valueOf(composed) shouldBe valueOf(decomposed)
    }

    it("ignores Unicode whitespace") {
      // Java and Python treat these separators differently unless they are normalised.
      valueOf("測試名字.\u00a0") shouldBe valueOf("測試名字")
      valueOf("測試名字\u2028") shouldBe valueOf("測試名字")
      valueOf("\u200f測試名字") shouldBe valueOf("測試名字")
      valueOf("測試名字.\u200f") shouldBe valueOf("測試名字")
    }

    it("hashes a lone surrogate") {
      // Mirrors the Python test: the surrogate is hashed as "?" in both.
      valueOf("測" + 0xd800.toChar) shouldBe
        "sha256:13299b9ad96dd69047d077393684eea4c405496abe685e017c70ed373d39c01a"
    }

    it("does not hash a blank label") {
      valueOf("") shouldBe ""
      valueOf("   ") shouldBe ""
      valueOf(".") shouldBe "."
    }
  }
}
