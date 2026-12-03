import json
import re
import time
import numpy as np
from typing import Any,List,Dict
from langchain_core.documents import Document
from langchain_google_genai import GoogleGenerativeAIEmbeddings
from ai_code_review_assistant_backend.config import settings

from sqlalchemy.orm import Session
from ai_code_review_assistant_backend.db.models import IndexedChunk


# 1. Load the SentanceTransformer model (cached locally after first download)
# MODEL_NAME='all-MiniLM-L6-v2'
# model=SentenceTransformer(MODEL_NAME)

def get_embeddings_model():
    if not settings.GEMINI_API_KEY:
        raise ValueError("GEMINI_API_KEY is not set.")
    return GoogleGenerativeAIEmbeddings(
        model="gemini-embedding-001",
        google_api_key=settings.GEMINI_API_KEY,
    )
def embed_documents(texts:List[str])->List[List[float]]:

  if not texts:
    return []
  ## Local  
  # embeddings=model.encode(texts,batch_size=32,convert_to_numpy=True)
  # return embeddings.tolist()
  ## production
  embeddings_model = get_embeddings_model() 
  return embeddings_model.embed_documents(texts)
  

def embed_text(text:str)->List[float]:
  """
  Generate a embedding vector for a single query  or code string
  """
  #Local
  # embedding=model.encode(text,convert_to_numpy=True)
  # return embedding.tolist()

  #Production
  embeddings_model = get_embeddings_model()
  return embeddings_model.embed_query(text)

def cosine_similarity(vec_a:List[float],vec_b:List[float])->float:
  """
  Compute cosine similarity between two embedding vectors.
  Returns a score between -1.0 and 1.0(higher = closer meaning).
  """

  #convert list in numpy arrays
  a=np.array(vec_a,dtype=np.float32)
  b=np.array(vec_b,dtype=np.float32)

  # finding the magnitude
  norm_a=np.linalg.norm(a)
  norm_b=np.linalg.norm(b)

  if norm_a ==0 or norm_b == 0:
    return 0.0
  
  return float(np.dot(a,b)/(norm_a*norm_b))


def save_chunk_embeddings(repo_id:int,db:Session)->int:
  """
  Find all the chunks in postgreSQL for this repo that dont have
  embeddings yet,
  generates their vectors in batches and saves them in postgreSQL
  """

  chunks=db.query(IndexedChunk).filter(
    IndexedChunk.repo_id == repo_id,
    IndexedChunk.embedding_json.is_(None)
    ).all()

  if not chunks:
    print("All chunks already have embeddings")
    return 0

  print(f"Generating Embeddings for {len(chunks)} chunks")

  batch_size = 40
  saved_count = 0

  for i in range(0, len(chunks), batch_size):
    batch_chunks = chunks[i:i + batch_size]
    texts = [chunk.content for chunk in batch_chunks]

    # Retry automatically on Gemini Free Tier 100-requests/min (429 RESOURCE_EXHAUSTED)
    vectors = None
    for attempt in range(4):
      try:
        vectors = embed_documents(texts)
        break
      except Exception as exc:
        err_msg = str(exc)
        is_rate_limit = "429" in err_msg or "RESOURCE_EXHAUSTED" in err_msg
        is_daily_limit = "PerDay" in err_msg
        if not is_rate_limit or is_daily_limit or attempt == 3:
          raise
        match = re.search(r"retry in (\d+(?:\.\d+)?)s", err_msg, flags=re.IGNORECASE)
        wait_seconds = (float(match.group(1)) + 2.0) if match else 60.0
        if wait_seconds > 120.0:
          raise
        print(f"Gemini embedding rate limit reached. Waiting {wait_seconds:.1f}s before retry...")
        time.sleep(wait_seconds)

    for chunk, vector in zip(batch_chunks, vectors):
      chunk.embedding_json = json.dumps(vector)
      saved_count += 1

    # Commit each batch immediately so completed embeddings are preserved
    db.commit()

  print(f"Successfully Saved embeddings for {saved_count} chunks in PostgreSQL")

  return saved_count


def search_codebase(query:str,repo_id:int,db:Session,top_k:int=5)->List[Dict[str,Any]]:
  """
  Semantic Search (RAG Retrieval):
  Takes a query,turns it into a vector,and finds the tok-K most
  relevant code chunks in PostgreSQL using Cosine Similarity
  """

  # 1.Turn your query into vector
  query_vector=embed_text(query)

  # 2.Fetch all chunks for this repository from PosgreSQL
  chunks=db.query(IndexedChunk).filter(
    IndexedChunk.repo_id==repo_id,
    IndexedChunk.embedding_json.isnot(None)
  ).all()

  if not chunks:
    return []

  # 3.calculate the similarity score for each chunk
  scored_chunks=[]
  for chunk in chunks:
    chunk_vector=json.loads(chunk.embedding_json)
    score=cosine_similarity(query_vector,chunk_vector)

    scored_chunks.append({
        "chunk_id": chunk.id,
        "file_path": chunk.file_path,
        "start_line": chunk.start_line,
        "end_line": chunk.end_line,
        "symbol_name": chunk.symbol_name,
        "language": chunk.language,
        "content": chunk.content,
        "similarity_score": round(score, 4)
    })

  #4.sort by highest similarity score first(closest meaning)
  scored_chunks.sort(key=lambda x:x['similarity_score'],reverse=True)

  # Return top K marches
  return scored_chunks[:top_k]





   



