from fastapi import FastAPI, HTTPException, Header
from pydantic import BaseModel
from transformers import pipeline
from keybert import KeyBERT
from sentence_transformers import SentenceTransformer, util
import os
import requests
import torch
from dotenv import load_dotenv
from typing import Dict, List, Optional
from nltk.corpus import wordnet
import nltk
import time

# Import Deepseek client from openai library
from openai import OpenAI

# Initialize NLTK data (run once)
try:
    nltk.data.find('corpora/wordnet')
except LookupError:
    nltk.download('wordnet')

load_dotenv()
app = FastAPI()
model = SentenceTransformer('paraphrase-MiniLM-L6-v2')
# The original summarizer is retained but not used for academic summarization.
summarizer = pipeline("summarization", model="facebook/bart-large-cnn")
sentiment_analyzer = pipeline(
    "sentiment-analysis",
    model="distilbert/distilbert-base-uncased-finetuned-sst-2-english",
    revision="714eb0f"
)
kw_model = KeyBERT()
emotion_classifier = pipeline(
    "text-classification",
    model="j-hartmann/emotion-english-distilroberta-base",
    return_all_scores=True
)

def deepseek_summarize(original_text: str, combined_articles_text: str, api_key: str) -> str:
    """
    Uses Deepseek's chat model to generate a single cohesive 100-word summary that references 
    the academic articles and highlights information relevant to the original input text.
    
    Args:
        original_text (str): The original input text.
        combined_articles_text (str): Combined academic articles information (titles and abstracts).
        api_key (str): Deepseek API key.
    
    Returns:
        str: A single 100-word summary returned by Deepseek, or the combined articles text if an error occurs.
    """
    try:
        client = OpenAI(api_key=api_key, base_url="https://api.deepseek.com")
        response = client.chat.completions.create(
            model="deepseek-chat",
            messages=[
                {
                    "role": "system", 
                    "content": "You are an expert at summarizing academic texts."
                },
                {
                    "role": "user", 
                    "content": (
                        "Given the following original text and academic articles, generate a single, "
                        "cohesive 100-word summary that references the academic articles and highlights "
                        "information relevant to the original text. Your summary does not need to include the words summary or 100 words. At the start of the summary state the percent accuracy rating you would give the original post based on the sources.\n\n"
                        f"Original text:\n{original_text}\n\n"
                        f"Academic articles:\n{combined_articles_text}"
                    )
                }
            ],
            stream=False
        )
        return response.choices[0].message.content.strip()
    except Exception as e:
        print("Deepseek summarization error:", e)
        return combined_articles_text

def deepseek_rewrite(text: str, api_key: str) -> str:
    """
    Uses Deepseek's chat model to rewrite text with a more neutral and unemotional tone.
    
    Args:
        text (str): Text to rewrite.
        api_key (str): Deepseek API key.
    
    Returns:
        str: The rewritten text returned by Deepseek, or the original text if an error occurs.
    """
    try:
        client = OpenAI(api_key=api_key, base_url="https://api.deepseek.com")
        response = client.chat.completions.create(
            model="deepseek-chat",
            messages=[
                {
                    "role": "system", 
                    "content": "You are an expert at rewriting text in a neutral tone."
                },
                {
                    "role": "user", 
                    "content": f"Please rewrite the following text in a neutral and unemotional tone:\n\n{text}"
                }
            ],
            stream=False
        )
        return response.choices[0].message.content.strip()
    except Exception as e:
        print("Deepseek rewriting error:", e)
        return text

def summarize_articles(articles: List[dict], original_text: str) -> str:
    """
    Summarizes the top 3 most relevant academic articles into one cohesive 100-word summary 
    that references the articles and highlights information relevant to the original text.
    Articles are filtered to those with non-empty abstracts and sorted by year (descending).
    
    Args:
        articles (List[dict]): A list of article dictionaries (with keys "title", "abstract", and "year").
        original_text (str): The original input text.
        
    Returns:
        str: A single 100-word summary for all top articles.
    """
    api_key = os.getenv("DEEPOSEEK_API_KEY")
    if not api_key:
        return "Deepseek API key not provided."
    
    filtered_articles = [article for article in articles if article.get("abstract")]
    filtered_articles.sort(key=lambda x: x.get("year", 0), reverse=True)
    top_articles = filtered_articles[:3]
    
    if not top_articles:
        return "No sufficient academic articles available for summarization."
    
    # Combine titles and abstracts into one text block
    combined_articles_text = "\n\n".join([
        f"Title: {article.get('title', 'Untitled')}\nAbstract: {article.get('abstract', '')}"
        for article in top_articles
    ])
    summary = deepseek_summarize(original_text, combined_articles_text, api_key)
    return summary

def get_wordnet_synonyms(word: str) -> List[str]:
    """Get WordNet synonyms for a word."""
    return list({lemma.name().replace('_', ' ') for syn in wordnet.synsets(word) for lemma in syn.lemmas()})

def get_bert_synonyms(keywords: List[str]) -> List[str]:
    """Safe BERT synonym expansion with proper tensor handling."""
    synonyms = set()
    for keyword in keywords:
        try:
            wordnet_syns = get_wordnet_synonyms(keyword)
            if not wordnet_syns:
                continue
            embeddings = model.encode([keyword] + wordnet_syns, convert_to_tensor=True)
            similarities = util.pytorch_cos_sim(embeddings[0].unsqueeze(0), embeddings[1:])
            valid_synonyms = [syn for syn, score in zip(wordnet_syns, similarities[0]) if score.item() > 0.6]
            synonyms.update(valid_synonyms)
        except Exception as e:
            print(f"Synonym error for '{keyword}': {str(e)}")
    return list(synonyms)

def formulate_search_query(keywords: List[str]) -> str:
    """
    Generate an optimized search query focusing on keywords and relevant synonyms.
    Appends terms to bias the search toward recent academic publications.
    """
    primary_terms = keywords[:3]
    expanded_synonyms = get_bert_synonyms(primary_terms)
    query_terms = list(dict.fromkeys(primary_terms + expanded_synonyms))
    query = " ".join(query_terms) + " recent academic"
    return query[:300]

def search_semantic_scholar(query: str, max_retries: int = 3, initial_delay: int = 10) -> List[dict]:
    """
    Search Semantic Scholar for relevant academic articles with retry for rate limiting.
    
    Args:
        query (str): The search query.
        max_retries (int): Maximum number of retries if rate limited.
        initial_delay (int): Delay before retrying (seconds).
    
    Returns:
        List[dict]: List of article data dictionaries.
    """
    url = "https://api.semanticscholar.org/graph/v1/paper/search"
    params = {
        "query": query,
        "fields": "title,authors,year,url,abstract",
        "limit": 10
    }
    retries = 0
    delay = initial_delay
    while retries < max_retries:
        try:
            response = requests.get(url, params=params)
            response.raise_for_status()
            return response.json().get("data", [])
        except requests.RequestException as e:
            if hasattr(e, 'response') and e.response is not None and e.response.status_code == 429:
                print(f"Rate limit exceeded. Retrying in {delay} seconds...")
                retries += 1
                delay *= 2
            else:
                print(f"Semantic Scholar API error: {str(e)}")
                return []
    print("Max retries exceeded. Please try again later.")
    return []

def fetch_academic_articles(text: str, keywords: List[str]) -> List[dict]:
    """
    Formulates a search query and fetches academic articles.
    
    Args:
        text (str): Original text input.
        keywords (List[str]): Keywords extracted from the text.
    
    Returns:
        List[dict]: Sorted list of academic articles.
    """
    query = formulate_search_query(keywords)
    articles = search_semantic_scholar(query)
    print("searched")
    articles = [a for a in articles if a.get('abstract')]
    articles.sort(key=lambda x: x.get('year', 0), reverse=True)
    return articles

class AnalysisRequest(BaseModel):
    text: str
    find_sources: Optional[bool] = True

@app.post("/analyze")
async def analyze_emotion(
    request: AnalysisRequest,
    x_api_key: str = Header(...)
):
    if x_api_key != os.getenv("API_KEY"):
        raise HTTPException(status_code=401, detail="Invalid API key")
    
    text = request.text.strip()
    if not text or len(text) > 1000:
        raise HTTPException(status_code=400, detail="Invalid text input")

    try:
        # Analyze emotions and sentiment
        emotion_results = emotion_classifier(text)[0]
        sorted_emotions = sorted(emotion_results, key=lambda x: x['score'], reverse=True)
        sentiment_result = sentiment_analyzer(text)[0]

        # Keyword extraction
        keywords = [kw[0] for kw in kw_model.extract_keywords(
            text, 
            keyphrase_ngram_range=(1, 2),
            stop_words='english',
            top_n=5
        )]

        academic_sources = []
        academic_summary = "No Academic Summary Available"
        if request.find_sources and keywords:
            academic_sources = fetch_academic_articles(text, keywords)
            academic_summary = summarize_articles(academic_sources, text)

        # Rewrite text to a more neutral tone using Deepseek
        deepseek_api_key = os.getenv("DEEPOSEEK_API_KEY")
        if not deepseek_api_key:
            raise HTTPException(status_code=500, detail="Deepseek API key not provided.")
        rewritten_text = deepseek_rewrite(text, deepseek_api_key)

        return {
            "sentiment": {
                "label": sentiment_result['label'],
                "score": round(sentiment_result['score'], 3)
            },
            "primary_emotion": {
                "label": sorted_emotions[0]['label'],
                "score": round(sorted_emotions[0]['score'], 3),
                "intensity": get_emotional_intensity(sorted_emotions[0]['score'])
            },
            "secondary_emotions": [
                {"label": e['label'], "score": round(e['score'], 3)} 
                for e in sorted_emotions[1:]
            ],
            "emotional_complexity": {
                "is_mixed": len(sorted_emotions) > 1 and sorted_emotions[0]['score'] - sorted_emotions[1]['score'] < 0.2,
                "diversity_score": round(len([e for e in sorted_emotions if e['score'] > 0.1]) / len(sorted_emotions), 3)
            },
            "keyword_insights": {
                "key_phrases": keywords,
                "emotional_triggers": [
                    phrase for phrase in keywords 
                    if any(emotion['label'] in phrase.lower() for emotion in sorted_emotions[:5])
                ]
            },
            "summary": academic_summary,
            "academic_sources": [
                {
                    "title": paper.get('title', 'Untitled'),
                    "authors": [a.get('name', '') for a in paper.get('authors', [])],
                    "year": paper.get('year', ''),
                    "url": paper.get('url', '#'),
                    "citationCount": paper.get('citationCount', 0)
                } for paper in academic_sources
            ],
            "full_breakdown": {
                e['label']: round(e['score'], 3) for e in sorted_emotions
            },
            "rewritten-text": rewritten_text
        }

    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

def get_emotional_intensity(score: float) -> str:
    if score >= 0.9: return "very high"
    if score >= 0.7: return "high"
    if score >= 0.5: return "moderate"
    return "low"

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
